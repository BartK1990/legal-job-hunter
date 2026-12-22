import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from jobhunter.__main__ import main
from jobhunter.db import iso
from jobhunter.discover import Discovery, career_link, detect_ats, pending, site_key
from jobhunter.fetch import Page
from jobhunter.freshness import now
from jobhunter.sources import build_sources
from jobhunter.web.app import create_app

from .conftest import FakeFetcher

BRAVE = "https://api.search.brave.com/res/v1/web/search"
HOME = """<html><head><title>Kancelaria Nowak | Strona główna</title></head><body>
  <a href="/prawo-pracy">Prawo pracy</a><a href="/blog/kariera">Kariera prawnika</a>
  <a href="https://www.pracuj.pl/praca/nowak">Kariera</a><a href="/kariera">Kariera</a>
  ul. Rynek 1, Wrocław</body></html>"""
CAREERS = "<html><body><h1>Kariera</h1><p>Zapraszamy prawników.</p></body></html>"
NOWAK = {"https://nowak.pl/": HOME, "https://nowak.pl/kariera": CAREERS}


def discovery(cfg, db, pages):
    lines = []
    return Discovery(cfg, db, fetcher=FakeFetcher(pages), log=lines.append)


def add_offer(db, url, company="Nowak", kind="search", **extra):
    oid = db.insert_offer({"fingerprint": url, "title": "Młodszy prawnik", "company": company, "url": url,
                           "first_seen": iso(now()), "last_seen": iso(now()), **extra})
    db.add_sighting(oid, "s", kind, url)


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)


def test_site_key():
    assert site_key("https://kariera.firma.pl/x") == site_key("http://www.firma.pl") == "firma.pl"
    assert site_key("https://www.firma.com.pl/") == "firma.com.pl"
    assert site_key("https://firma.traffit.com/public") == "firma.traffit.com"


def test_career_link_ignores_services_blogs_and_portals():
    assert career_link(HOME, "https://nowak.pl/") == "https://nowak.pl/kariera"
    assert career_link('<a href="/prawo-pracy">Prawo pracy</a><a href="/rodo">RODO</a>', "https://n.pl/") is None
    assert career_link('<a href="https://jobs.lever.co/acme">Careers</a>', "https://n.pl/") == "https://jobs.lever.co/acme"


def test_embed_address_is_not_a_company_id():
    assert detect_ats("https://boards.greenhouse.io/embed/job_app?token=1") is None
    assert detect_ats("https://boards.greenhouse.io/acme/jobs/1") == ("greenhouse", {"board": "acme"})


def test_employers_behind_stored_offers(cfg, db):
    add_offer(db, "https://nowak.pl/oferty/1")
    add_offer(db, "https://nowak.pl/oferty/2")
    add_offer(db, "https://jobs.lever.co/acme/123", company="Acme")
    add_offer(db, "https://portal.example/1", kind="portal")
    add_offer(db, "https://www.linkedin.com/jobs/1")
    add_offer(db, "https://article.example/1", hidden_reason="AI: not a job offer")
    d = discovery(cfg, db, NOWAK)
    assert d.run()["new"] == 2
    rows = {s["key"]: s for s in pending(cfg, db)}
    assert set(rows) == {"nowak.pl", "lever:acme"}
    assert json.loads(rows["nowak.pl"]["params"]) == {"url": "https://nowak.pl/kariera"}
    assert "Młodszy prawnik" in rows["nowak.pl"]["reason"]
    assert not build_sources(cfg, db)  # nothing is scanned before it is approved
    again = discovery(cfg, db, NOWAK)
    assert again.run()["new"] == 0 and not again.fetcher.calls


def test_web_search_needs_legal_and_nearby(cfg, db, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    cfg["discovery"]["queries"] = ["q"]
    results = [
        {"url": "https://nowak.pl/zespol", "title": "Kancelaria prawna Nowak", "description": "Zespół"},
        {"url": "https://gdansk.pl/", "title": "Kancelaria prawna Gdańsk", "description": ""},
        {"url": "https://piekarnia.pl/", "title": "Piekarnia Wrocław", "description": "Chleb"},
        {"url": "https://www.gowork.pl/x", "title": "Kancelaria prawna Wrocław", "description": ""},
    ]
    pages = {**NOWAK, BRAVE: {"web": {"results": results}},
             "https://gdansk.pl/": '<a href="/kariera">Kariera</a>', "https://gdansk.pl/kariera": CAREERS}
    d = discovery(cfg, db, pages)
    d.run()
    [s] = pending(cfg, db)
    assert s["key"] == "nowak.pl" and s["company"] == "Kancelaria Nowak"
    assert "https://piekarnia.pl/" not in d.fetcher.calls


def test_recruiting_system_behind_careers_page_and_known_sources(cfg, db):
    pages = {"https://acme.pl/": '<a href="/careers">Careers</a>',
             "https://acme.pl/careers": '<a href="https://boards.greenhouse.io/acme">Open roles</a>'}
    cfg["sources"] = [{"type": "page", "url": "https://www.nowak.pl/kariera"}]
    d = discovery(cfg, db, {**NOWAK, **pages})
    assert d.suggest("https://nowak.pl/") == "known"
    assert d.suggest("https://acme.pl/o/1") == "new"
    assert pending(cfg, db)[0]["key"] == "greenhouse:acme"
    # added by hand meanwhile: no longer waiting
    cfg["sources"].append({"type": "greenhouse", "board": "acme"})
    assert pending(cfg, db) == []


def test_site_without_careers_page_is_retried_later(cfg, db):
    assert discovery(cfg, db, {"https://nowak.pl/": "<p>Wrocław</p>"}).suggest("https://nowak.pl/") == "skipped"
    assert pending(cfg, db) == []
    assert discovery(cfg, db, NOWAK).suggest("https://nowak.pl/") == "known"
    with db.tx():
        db.conn.execute("UPDATE suggestions SET created_at = ?", (iso(now() - timedelta(days=31)),))
    assert discovery(cfg, db, NOWAK).suggest("https://nowak.pl/") == "new"
    assert len(pending(cfg, db)) == 1


def test_network_error_does_not_rule_a_site_out(cfg, db):
    d = discovery(cfg, db, {})

    def down(*a, **k):
        raise httpx.ConnectError("down")
    d.fetcher.get = down
    assert d.suggest("https://nowak.pl/") == "failed"
    assert discovery(cfg, db, NOWAK).suggest("https://nowak.pl/") == "new"


def test_max_sites(cfg, db):
    cfg["discovery"]["max_sites"] = 2
    for n in range(5):
        add_offer(db, f"https://firm{n}.pl/1")
    d = discovery(cfg, db, {})
    d.run()
    assert len(d.fetcher.calls) == 2


def test_import_companies(cfg, db):
    totals = discovery(cfg, db, NOWAK).import_companies([
        {"company": "Nowak", "url": "https://nowak.pl/kariera", "location": "Wrocław", "reason": "Prawo IT"},
        {"company": "Dead", "url": "https://dead.pl/kariera"}, {"company": "No url"},
        {"url": "javascript:alert(1)"}, "junk"])
    assert totals == {"new": 1, "known": 0, "skipped": 4, "failed": 0}
    [s] = pending(cfg, db)
    assert (s["company"], s["location"], s["reason"]) == ("Nowak", "Wrocław", "Prawo IT")
    with pytest.raises(ValueError):
        discovery(cfg, db, {}).import_companies("x")


def test_import_companies_command_reports_bad_file(tmp_path, capsys, monkeypatch):
    conf = tmp_path / "c.yaml"
    conf.write_text(f"data_dir: {json.dumps(str(tmp_path))}\n")
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert main(["--config", str(conf), "import-companies", str(bad)]) == 1
    assert "Cannot import" in capsys.readouterr().err


def test_approving_and_ignoring_in_the_app(cfg, db):
    pages = {**NOWAK, "https://inna.pl/kariera": CAREERS}
    discovery(cfg, db, pages).import_companies([{"company": "Nowak", "url": "https://nowak.pl/kariera"},
                                                {"company": "Inna", "url": "https://inna.pl/kariera"}])
    ids = {s["company"]: s["id"] for s in pending(cfg, db)}
    c = TestClient(create_app(cfg, db))
    assert "Suggested companies (2)" in c.get("/sources").text
    for _ in range(2):  # a double click adds it once
        c.post(f"/suggestions/{ids['Nowak']}/add", data={"company": "Nowak i Wspólnicy", "location": "Wrocław"})
    [src] = build_sources(cfg, db)
    assert src.name == "Nowak i Wspólnicy" and src.kind == "company"
    assert src.params["url"] == "https://nowak.pl/kariera" and src.params["location"] == "Wrocław"
    c.post(f"/suggestions/{ids['Inna']}/ignore")
    assert pending(cfg, db) == [] and "Ignored (1)" in c.get("/sources").text
    assert discovery(cfg, db, pages).suggest("https://inna.pl/") == "known"
    c.post(f"/suggestions/{ids['Inna']}/restore")
    assert len(pending(cfg, db)) == 1
    assert c.post(f"/suggestions/{ids['Inna']}/nope").status_code == 404


def searching(cfg, db, answer):
    """A discovery whose web search is `answer(query, page) -> (status, results, more)`; also returns the searches."""
    d, asked = discovery(cfg, db, {}), []
    other = d.fetcher.get

    def get(url, params=None, **kw):
        if url != BRAVE:
            return other(url, params=params, **kw)
        asked.append((params["q"], params.get("offset", 0)))
        status, results, more = answer(*asked[-1])
        return Page(url, status, json.dumps({"query": {"more_results_available": more}, "web": {"results": results}}),
                    "application/json")
    d.fetcher.get = get
    return d, asked


def hit(name):
    return {"url": f"https://{name}.pl/", "title": "Kancelaria prawna Wrocław", "description": ""}


def test_searches_rotate_and_go_deeper_between_runs(cfg, db, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    cfg["discovery"].update(queries=["a", "b", "c"], max_searches=2)
    runs = []
    for _ in range(3):
        d, asked = searching(cfg, db, lambda q, page: (200, [], True))
        d.run()
        runs.append(asked)
    assert runs == [[("a", 0), ("b", 0)], [("c", 0), ("a", 1)], [("b", 1), ("c", 1)]]


@pytest.mark.parametrize("last", [(200, [], False), (422, [], True)])
def test_a_finished_search_starts_over_in_the_next_run(cfg, db, monkeypatch, last):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    cfg["discovery"].update(queries=["a"], max_searches=9)
    for _ in range(2):
        d, asked = searching(cfg, db, lambda q, page: last if page == 2 else (200, [], True))
        d.run()
        assert asked == [("a", 0), ("a", 1), ("a", 2)]


def test_search_stops_at_the_last_page_brave_serves(cfg, db, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    cfg["discovery"].update(queries=["a"], max_searches=50)
    d, asked = searching(cfg, db, lambda q, page: (200, [], True))
    d.run()
    assert asked == [("a", n) for n in range(10)]


def test_page_cut_short_or_failed_is_read_again(cfg, db, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    cfg["discovery"].update(queries=["a"], max_searches=1, max_sites=2)
    seen = []
    for _ in range(2):
        d, asked = searching(cfg, db, lambda q, page: (200, [hit(f"firm{n}") for n in range(3)], True))
        d.run()
        assert asked == [("a", 0)]
        seen.append([u for u in d.fetcher.calls if u != BRAVE])
    assert seen == [["https://firm0.pl/", "https://firm1.pl/"], ["https://firm2.pl/"]]
    for status in (429, 200):
        d, asked = searching(cfg, db, lambda q, page: (status, [], True))
        d.run()
        assert asked == [("a", 1)]
