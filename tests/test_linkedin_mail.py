import imaplib
from email.message import EmailMessage

import httpx
import pytest
from fastapi.testclient import TestClient

from jobhunter.db import DB
from jobhunter.fetch import Blocked, Fetcher
from jobhunter.pipeline import Scanner
from jobhunter.sources import build_sources
from jobhunter.sources import linkedin_mail as lm
from jobhunter.web.app import create_app

from .conftest import FakeFetcher

# Made up after the general layout of LinkedIn's alerts; not a copy of a real one.
LINK = "https://www.linkedin.com/comm/jobs/view/{}/?trackingId=abc&midToken=secret"


def card(jid, title, line):
    url = LINK.format(jid)
    return (f'<table><tr><td><a href="{url}"><img alt="logo"></a></td><td><a href="{url}">{title}</a>'
            f'<p>{line}</p><p>Actively recruiting</p></td></tr></table>')


def text_block(jid, title, company, city):
    return f"{title}\n{company}\n{city}\n\nThis company is actively hiring\nView job: {LINK.format(jid)}\n\n{'-' * 40}\n"


CARDS = [
    ("4000000001", "Młodszy prawnik", "Kancelaria Nowak", "Wrocław, Dolnośląskie, Poland (Hybrid)"),
    ("4000000002", "Compliance Specialist", "Acme", "Polska (Zdalnie)"),
    ("4000000003", "Legal Counsel", "Beta", "Warszawa, Mazowieckie, Poland (On-site)"),
]


def mail(html=None, text=None, date="Mon, 21 Dec 2026 08:00:00 +0100"):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = "jobalerts-noreply@linkedin.com", "Nowe oferty: prawnik", date
    m.set_content(text or "HTML only")
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()


HTML = "<html><body><h1>Your job alert</h1>" + "".join(card(i, t, f"{c} · {p}") for i, t, c, p in CARDS) + \
       '<a href="https://www.linkedin.com/comm/jobs/search?x=1">See all jobs</a></body></html>'
TEXT = "Your job alert for prawnik\nNew jobs match your preferences.\nSee them below\n\n" + \
       "".join(text_block(*c) for c in CARDS)


@pytest.mark.parametrize("raw", [mail(HTML), mail(None, TEXT), mail(HTML, TEXT)], ids=["html", "text", "both"])
def test_reads_offers_from_an_alert(raw):
    offers, links = lm.parse_alert(raw)
    assert links == 3
    assert [(o.title, o.company) for o in offers] == [(t, c) for _, t, c, _ in CARDS]
    assert offers[0].url == "https://www.linkedin.com/jobs/view/4000000001/"  # no personal tokens
    assert offers[0].location.startswith("Wrocław") and offers[0].remote is None
    assert offers[1].location == "" and offers[1].remote is True
    assert offers[0].last_modified.day == 21


def test_one_offer_wrapped_links_and_other_mail():
    wrapped = "https://eur01.safelinks.example/?url=https%3A%2F%2Fpl.linkedin.com%2Fjobs%2Fview%2Fprawnik-w-acme-4000000009%3Fx%3D1"
    [o], n = lm.parse_alert(mail(f'<p>Hello</p><div><a href="{wrapped}">Prawnik</a><p>Acme · Opole</p></div>'))
    assert (o.title, o.company, o.location, n) == ("Prawnik", "Acme", "Opole", 1)
    assert o.url.endswith("/4000000009/")
    assert lm.parse_alert(mail("<p>Your verification code</p>")) == ([], 0)
    assert lm.parse_alert(mail('<a href="https://evil.example/jobs/view/4000000001">Prawnik</a>')) == ([], 0)


class FakeImap:
    error = imaplib.IMAP4.error
    messages = []
    password = "good"

    def __init__(self, host, ssl_context=None, timeout=None):
        assert ssl_context.check_hostname
        self.calls = FakeImap.calls = [("host", host)]

    def login(self, user, password):
        if password != self.password:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def select(self, folder, readonly=False):
        assert readonly
        return ("OK", [b"1"]) if folder == '"INBOX"' else ("NO", [b""])

    def search(self, charset, *criteria):
        assert criteria[0] == "SINCE"
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, num, what):
        assert "PEEK" in what  # must not mark mail as read
        return "OK", [(b"1 (BODY[] {9}", self.messages[int(num) - 1]), b")"]

    def logout(self):
        self.calls.append("logout")


@pytest.fixture
def mailbox(monkeypatch):
    monkeypatch.setattr(lm.imaplib, "IMAP4_SSL", FakeImap)
    monkeypatch.setenv("JOBS_MAIL_USER", "alerts@example.com")
    monkeypatch.setenv("JOBS_MAIL_PASSWORD", "good")
    monkeypatch.delenv("JOBS_MAIL_HOST", raising=False)
    monkeypatch.setattr(FakeImap, "messages", [mail(HTML, TEXT)])


def scan(cfg, db, **params):
    cfg["sources"] = [{"name": "LinkedIn job alerts", "type": "linkedin_mail", **params}]
    lines = []
    scanner = Scanner(cfg, db, fetcher=FakeFetcher({}), log=lines.append)
    return scanner, scanner.scan(build_sources(cfg, db)), "\n".join(lines)


def test_scan_keeps_offers_nearby_and_remote(cfg, db, mailbox):
    scanner, totals, _ = scan(cfg, db)
    assert totals["errors"] == 0
    assert {r["title"] for r in db.q("SELECT title FROM offers")} == {"Młodszy prawnik", "Compliance Specialist"}
    assert FakeImap.calls == [("host", "imap.gmail.com"), "logout"]
    _, again, _ = scan(cfg, db)
    assert again["new"] == 0
    scanner.check_links()
    assert scanner.fetcher.calls == []  # never opens LinkedIn


def test_mailbox_problems_are_explained(cfg, db, mailbox, monkeypatch):
    assert "no mail folder called 'Jobs'" in scan(cfg, db, folder="Jobs")[2]
    monkeypatch.setattr(FakeImap, "messages", [mail(f'<a href="{LINK.format(4000000001)}"><img></a>')])
    assert "layout may have changed" in scan(cfg, db)[2]
    monkeypatch.setenv("JOBS_MAIL_PASSWORD", "wrong-secret")
    log = scan(cfg, db)[2]
    assert "refused the login" in log and "wrong-secret" not in log
    monkeypatch.delenv("JOBS_MAIL_PASSWORD")
    _, totals, log = scan(cfg, db)
    assert "skipped" in log and totals["errors"] == 0


def test_offer_found_elsewhere_gets_a_link_the_app_can_open(cfg, db, mailbox):
    from jobhunter.models import RawOffer
    scanner, _, _ = scan(cfg, db)
    scanner.process(RawOffer("Młodszy prawnik", "https://nowak.pl/oferta", "Nowak", "company", "Kancelaria Nowak",
                             "Wrocław", "Pełny opis"))
    row = db.one("SELECT * FROM offers WHERE title = 'Młodszy prawnik'")
    assert row["url"] == "https://nowak.pl/oferta" and row["description"] == "Pełny opis"


def test_fetcher_never_opens_linkedin(cfg):
    cfg["http"]["respect_robots"] = False

    def fail(request):
        raise AssertionError("contacted LinkedIn")

    fetcher = Fetcher(cfg, httpx.Client(transport=httpx.MockTransport(fail)))
    with pytest.raises(Blocked):
        fetcher.get("https://pl.linkedin.com/jobs/view/1")


FORM = {"user": "alerts@example.com", "password": "good", "host": ""}


@pytest.fixture
def web(cfg, tmp_path, mailbox, monkeypatch):
    monkeypatch.delenv("JOBS_MAIL_USER")
    monkeypatch.delenv("JOBS_MAIL_PASSWORD")
    return TestClient(create_app(cfg, DB(tmp_path / "jobs.sqlite3")))


def test_mailbox_saved_in_the_web_ui_is_kept_and_scanned(cfg, tmp_path, web):
    assert web.post("/mailbox", data=FORM).json()["ok"]
    reopened = DB(tmp_path / "jobs.sqlite3")  # as after a restart
    [src] = build_sources(cfg, reopened)  # no config.yaml entry needed
    assert (src.type, src.mailbox.user, src.mailbox.password) == ("linkedin_mail", "alerts@example.com", "good")
    assert Scanner(cfg, reopened, fetcher=FakeFetcher({}), log=lambda m: None).scan()["kept"] == 2
    page = web.get("/sources").text
    assert "alerts@example.com" in page and "Password stored" in page and 'value="good"' not in page
    assert "good" not in repr(src.mailbox)
    web.post("/mailbox/forget")
    assert build_sources(cfg, reopened) == []


def test_mailbox_test_button(cfg, web, monkeypatch):
    ok = web.post("/mailbox/test", data=FORM).json()
    assert ok["ok"] and "3 LinkedIn offer(s)" in ok["message"] and "Legal Counsel, Beta" in ok["message"]
    assert build_sources(cfg, web.app.state.db) == []  # testing saves nothing
    bad = web.post("/mailbox/test", data={**FORM, "password": "wrong-secret"}).json()
    assert not bad["ok"] and "refused the login" in bad["message"] and "wrong-secret" not in bad["message"]
    monkeypatch.setattr(FakeImap, "messages", [])
    assert "No e-mails" in web.post("/mailbox/test", data=FORM).json()["message"]

    def unreachable(*args, **kwargs):
        raise OSError("name not known")
    monkeypatch.setattr(lm.imaplib, "IMAP4_SSL", unreachable)
    assert "Cannot connect to imap.gmail.com" in web.post("/mailbox/test", data=FORM).json()["message"]


def test_stored_password_is_only_reused_for_the_same_mailbox(web):
    blank = {**FORM, "password": ""}
    assert web.post("/mailbox", data=blank).json()["message"] == "Enter the password."
    web.post("/mailbox", data=FORM)
    assert web.post("/mailbox/test", data=blank).json()["ok"]
    assert web.post("/mailbox", data=blank).json()["ok"]
    for change in ({"host": "imap.evil.example"}, {"user": "other@example.com"}):
        for path in ("/mailbox", "/mailbox/test"):
            assert "enter the password again" in web.post(path, data={**blank, **change}).json()["message"]


def test_gmail_app_password_may_be_pasted_with_spaces():
    assert lm.Mailbox("a@gmail.com", "abcd efgh ijkl mnop").password == "abcdefghijklmnop"
    assert lm.Mailbox("a@x.pl", "with space", "imap.x.pl").password == "with space"
