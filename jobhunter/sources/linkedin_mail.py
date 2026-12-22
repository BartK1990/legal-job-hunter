"""LinkedIn job alerts, read from a mailbox that receives LinkedIn's alert e-mails.

LinkedIn blocks automated readers, so the app never opens linkedin.com. It reads the alert e-mails over
IMAP (read only: nothing is deleted, moved or marked as read) and takes title, company and city from them.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import os
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Iterable
from urllib.parse import unquote

from bs4 import BeautifulSoup

from ..freshness import UTC, now
from ..models import RawOffer
from ..text import fold
from .base import Context, Source

_JOB = re.compile(r"https?://(?:[\w-]+\.)?linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#\s\"'<>]*-)?(\d{6,})", re.I)
_SEPARATOR = re.compile(r"^\s*[-=_*]{5,}\s*$")
_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
_BULLET = re.compile(r"\s+[·•]\s+")
_REMOTE = re.compile(r"\b(remote|zdaln\w*)\b")
LAYOUT_CHANGED = "found LinkedIn offer links but could not read any: the e-mail layout may have changed"
_COUNTRY_ONLY = re.compile(r"^(poland|polska)\s*(\(.*\))?$")


def _job_id(url: str) -> str | None:
    m = _JOB.search(url) or _JOB.search(unquote(url))  # some mail systems wrap links in their own
    return m.group(1) if m else None


def _clean(line: str) -> str:
    return " ".join(_INVISIBLE.sub("", line).split())


def _from_html(html: str) -> dict[str, tuple[str, str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    links: dict[str, list] = {}
    for a in soup.find_all("a", href=True):
        if jid := _job_id(a["href"]):
            links.setdefault(jid, []).append(a)
    ids_inside: dict[int, set[str]] = {}
    for jid, anchors in links.items():
        for a in anchors:
            for node in (a, *a.parents):
                ids_inside.setdefault(id(node), set()).add(jid)
    out = {}
    for jid, anchors in links.items():
        title = ""
        for a in anchors:  # the first link is often just the company logo
            title = next((t for t in map(_clean, a.stripped_strings) if t), "")
            if title:
                break
        if not title:
            continue
        card = a
        for node in a.parents:  # the largest block that is about this offer only
            if len(ids_inside[id(node)]) > 1:
                break
            card = node
        lines = [t for t in map(_clean, card.stripped_strings) if t]
        after = lines[lines.index(title) + 1:] if title in lines else []
        company = location = ""
        for line in after[:3]:
            parts = _BULLET.split(line, maxsplit=1)
            if len(parts) == 2:
                company, location = parts
                break
        out[jid] = (title, company, location)
    return out


def _from_text(text: str) -> dict[str, tuple[str, str, str]]:
    """The plain text version: title, company and city on lines of their own, then the link."""
    out: dict[str, tuple[str, str, str]] = {}
    paragraphs: list[list[str]] = [[]]
    for raw in text.splitlines():
        line = _clean(raw)
        jid = _job_id(line)
        if jid:
            full = [p for p in paragraphs if len(p) >= 3]
            if full and jid not in out:
                title, company, location = full[-1][:3]
                out[jid] = (title, company, location)
        if jid or _SEPARATOR.match(line):
            paragraphs = [[]]
        elif line:
            paragraphs[-1].append(line)
        else:
            paragraphs.append([])
    return out


def _part(msg: EmailMessage, subtype: str) -> str:
    for part in msg.walk():
        if part.get_content_type() == f"text/{subtype}":
            try:
                return part.get_content()
            except (LookupError, UnicodeError):  # unknown or wrong charset
                return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return ""


def _date(msg: EmailMessage) -> datetime | None:
    try:
        d = parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def parse_alert(raw: bytes, source: str = "LinkedIn", kind: str = "portal") -> tuple[list[RawOffer], int]:
    """Offers in one e-mail, and how many different offers it links to."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    html, text = _part(msg, "html"), _part(msg, "plain")
    in_html, in_text = _from_html(html), _from_text(text)
    body = html + "\n" + text
    ids = dict.fromkeys(m.group(1) for m in _JOB.finditer(body + "\n" + unquote(body)))
    offers = []
    for jid in ids:
        found = [f for f in (in_html.get(jid), in_text.get(jid)) if f]
        if not found:
            continue
        # the version that names the company knows more
        title, company, location = next((f for f in found if f[1]), found[0])
        remote = True if _REMOTE.search(fold(location)) else None
        if _COUNTRY_ONLY.match(fold(location)):
            location = ""  # a whole country is no workplace; measured from its middle, it would be too far
        offers.append(RawOffer(
            title=title, company=company, location=location, remote=remote,
            url=f"https://www.linkedin.com/jobs/view/{jid}/",  # without the personal tracking codes
            source=source, source_kind=kind,
            last_modified=_date(msg)))  # close to the publication date, but not exact
    return offers, len(ids)


def _quoted(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


DEFAULT_HOST = "imap.gmail.com"
SETTING = "mailbox"


@dataclass
class Mailbox:
    user: str
    password: str = field(repr=False)
    host: str = DEFAULT_HOST

    def __post_init__(self):
        self.user, self.host = self.user.strip(), self.host.strip() or DEFAULT_HOST
        if self.host == DEFAULT_HOST:  # Google shows app passwords in groups of four letters
            self.password = "".join(self.password.split())


def saved_mailbox(db) -> Mailbox | None:
    """The mailbox saved on the Sources page."""
    saved = db.get_setting(SETTING) if db is not None else None
    return Mailbox(**saved) if saved else None


def env_mailbox() -> Mailbox | None:
    user, password = os.environ.get("JOBS_MAIL_USER"), os.environ.get("JOBS_MAIL_PASSWORD")
    return Mailbox(user, password, os.environ.get("JOBS_MAIL_HOST") or DEFAULT_HOST) if user and password else None


class LinkedInMailSource(Source):
    type = "linkedin_mail"
    default_kind = "portal"
    mailbox: Mailbox | None = None  # saved in the web UI; the JOBS_MAIL_* variables otherwise

    def _connect(self, mailbox: Mailbox) -> imaplib.IMAP4_SSL:
        try:
            return imaplib.IMAP4_SSL(mailbox.host, ssl_context=ssl.create_default_context(), timeout=30)
        except (OSError, UnicodeError, imaplib.IMAP4.error) as exc:
            raise RuntimeError(f"cannot connect to {mailbox.host}: {exc}") from exc

    def _messages(self, mailbox: Mailbox, limit: int) -> Iterable[bytes]:
        folder = str(self.params.get("folder", "INBOX"))
        since = now() - timedelta(days=self.max_age_days)
        box = self._connect(mailbox)
        try:
            try:
                box.login(mailbox.user, mailbox.password)
            except UnicodeError:
                raise RuntimeError("the mail address and password can only have plain letters, digits and "
                                   "symbols (no ą, ł, ó...)") from None
            except imaplib.IMAP4.error as exc:
                raise RuntimeError(f"the mail server {mailbox.host} refused the login; check the address and password "
                                   "(Gmail needs an app password)") from exc
            status, _ = box.select(_quoted(folder), readonly=True)
            if status != "OK":
                raise RuntimeError(f"no mail folder called {folder!r}")
            # imaplib.Time2Internaldate and strftime("%b") follow the computer's language; IMAP wants English
            month = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[since.month - 1]
            status, data = box.search(None, "SINCE", f"{since.day}-{month}-{since.year}")
            if status != "OK":
                raise RuntimeError(f"could not search the mail folder {folder!r}")
            for num in (data[0] or b"").split()[-limit:]:
                status, parts = box.fetch(num.decode(), "(BODY.PEEK[])")
                if status == "OK":
                    yield from (p[1] for p in parts if isinstance(p, tuple))
        finally:
            try:
                box.logout()
            except (imaplib.IMAP4.error, OSError):
                pass

    @property
    def max_age_days(self) -> int:
        return int(self.params.get("max_age_days", 14))

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        mailbox = self.mailbox or env_mailbox()
        if not mailbox:
            ctx.log("  - skipped: set up the mailbox on the Sources page to read LinkedIn job alerts")
            return
        mails = linked = read = 0
        for raw in self._messages(mailbox, int(self.params.get("max_messages", 200))):
            offers, links = parse_alert(raw, self.name, self.kind)
            mails += 1
            linked += links
            read += len(offers)
            yield from offers
        ctx.log(f"  {mails} e-mail(s), {linked} LinkedIn offer link(s)")
        if linked and not read:
            raise ValueError(LAYOUT_CHANGED)

    def test(self, mailbox: Mailbox) -> str:
        """Log in and read the newest e-mails, without storing anything. Says what was found."""
        mails = linked = 0
        offers: list[RawOffer] = []
        for raw in self._messages(mailbox, 20):
            found, links = parse_alert(raw, self.name, self.kind)
            mails += 1
            linked += links
            offers += found
        if linked and not offers:
            raise ValueError(LAYOUT_CHANGED)
        if not mails:
            return f"Connected. No e-mails from the last {self.max_age_days} days yet."
        if not offers:
            return f"Connected. Read {mails} e-mail(s), but none is a LinkedIn job alert."
        o = offers[-1]
        example = ", ".join(x for x in (o.title, o.company, o.location) if x)
        return f"Connected. Read {mails} e-mail(s) with {len(offers)} LinkedIn offer(s), for example: {example}."
