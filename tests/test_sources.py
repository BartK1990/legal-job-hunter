from jobhunter.rules import Rules
from jobhunter.sources import Context, build_sources, detect
from jobhunter.sources.ats import Greenhouse, Lever, Recruitee, SmartRecruiters, Workable
from jobhunter.sources.feeds import RssSource, parse_feed
from jobhunter.sources.jsonld import offers_from_html
from jobhunter.sources.page import PageSource

from .conftest import FakeFetcher, job, jsonld_page


def ctx(cfg, pages, llm=None):
    return Context(cfg=cfg, fetcher=FakeFetcher(pages), rules=Rules(cfg), llm=llm, log=lambda m: None)


def test_jsonld_job_posting():
    html = jsonld_page({"@graph": [job("Młodszy prawnik", remote=True, valid="2027-01-31")]})
    [o] = offers_from_html(html, "https://x.pl/o/1", "src", "company")
    assert o.title == "Młodszy prawnik" and o.company.startswith("Kancelaria")
    assert o.location == "Wrocław" and o.remote is True
    assert o.posted_at and o.valid_through.year == 2027
    assert "zespołu prawnego" in o.description


def test_detect_recruiting_systems():
    assert detect("https://boards.greenhouse.io/acme") == ("greenhouse", {"board": "acme"})
    assert detect("https://jobs.eu.lever.co/acme/123") == ("lever", {"company_id": "acme", "eu": True})
    assert detect("https://acme.recruitee.com/o/lawyer")[0] == "recruitee"
    assert detect("https://jobs.smartrecruiters.com/Acme1/744")[1] == {"company_id": "Acme1"}
    assert detect("https://apply.workable.com/acme/")[1] == {"company_id": "acme"}
    assert detect("https://firma.pl/kariera") == ("page", {"url": "https://firma.pl/kariera"})
    assert detect("https://firma.pl/feed/")[0] == "rss"


def test_ats_feeds(cfg):
    pages = {
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs": {"jobs": [
            {"title": "Legal Counsel", "absolute_url": "https://g/1", "location": {"name": "Wrocław"},
             "content": "&lt;p&gt;Contracts&lt;/p&gt;", "first_published": "2026-12-01T00:00:00Z"}]},
        "https://api.lever.co/v0/postings/acme": [
            {"text": "Paralegal", "hostedUrl": "https://l/1", "categories": {"location": "Poland"},
             "workplaceType": "remote", "descriptionPlain": "Support legal team", "createdAt": 1765000000000}],
        "https://acme.recruitee.com/api/offers/": {"offers": [
            {"title": "Junior Compliance Specialist", "careers_url": "https://r/1", "city": "Wrocław",
             "country": "Poland", "remote": False, "published_at": "2026-12-10 10:00:00 UTC",
             "description": "<p>AML</p>"}]},
        "https://api.smartrecruiters.com/v1/companies/Acme/postings": {"content": [
            {"id": "7", "name": "Prawnik", "releasedDate": "2026-12-12T10:00:00.000Z",
             "location": {"city": "Wrocław", "remote": False}, "company": {"name": "Acme"},
             "ref": "https://api.smartrecruiters.com/v1/companies/Acme/postings/7"}]},
        "https://api.smartrecruiters.com/v1/companies/Acme/postings/7": {
            "jobAd": {"sections": {"jobDescription": {"text": "<p>Umowy handlowe</p>"}}}},
        "https://apply.workable.com/api/v1/widget/accounts/acme": {"name": "Acme", "jobs": [
            {"title": "Legal Assistant", "url": "https://w/1", "city": "Wrocław", "country": "Poland",
             "telecommuting": True, "published_on": "2026-12-15", "description": "<p>x</p>"}]},
    }
    c = ctx(cfg, pages)
    [g] = Greenhouse("g", {"board": "acme"}).fetch(c)
    assert g.title == "Legal Counsel" and g.description == "Contracts" and g.posted_at.day == 1
    [l] = Lever("l", {"company_id": "acme"}).fetch(c)
    assert l.remote and l.posted_at.year == 2025
    [r] = Recruitee("r", {"company_id": "acme"}).fetch(c)
    assert r.location == "Wrocław, Poland" and r.posted_at.day == 10
    [s] = SmartRecruiters("s", {"company_id": "Acme"}).fetch(c)
    assert s.url == "https://jobs.smartrecruiters.com/Acme/7" and "Umowy" in s.description
    [w] = Workable("w", {"company_id": "acme"}).fetch(c)
    assert w.remote and w.company == "Acme"


def test_career_page_follows_legal_links(cfg):
    listing = """<html><body><h1>Kariera</h1>
      <a href="/oferty/prawnik">Młodszy prawnik (k/m)</a>
      <a href="/oferty/ksiegowa">Księgowa</a>
      <a href="https://other.site/x">Prawnik gdzie indziej</a>
      <a href="mailto:hr@firma.pl">Napisz</a></body></html>"""
    detail = "<html><body><h1>Młodszy prawnik (k/m)</h1><p>Wrocław. Data publikacji: 10.12.2026</p></body></html>"
    c = ctx(cfg, {"https://firma.pl/kariera": listing, "https://firma.pl/oferty/prawnik": detail})
    [o] = PageSource("Firma", {"url": "https://firma.pl/kariera", "company": "Firma"}).fetch(c)
    assert o.title == "Młodszy prawnik (k/m)" and o.company == "Firma"
    assert "Data publikacji" in o.description
    assert "https://firma.pl/oferty/ksiegowa" not in c.fetcher.calls


def test_portal_page_with_link_pattern(cfg):
    listing = """<a href="/praca/x,oferta,1">Specjalista</a><a href="/praca/y,oferta,2">Asystent</a>
                 <a href="/o-nas">O nas</a>"""
    c = ctx(cfg, {"https://portal.pl/s": listing,
                  "https://portal.pl/praca/x,oferta,1": jsonld_page(job("Specjalista ds. umów")),
                  "https://portal.pl/praca/y,oferta,2": jsonld_page(job("Asystent prawny"))})
    out = list(PageSource("P", {"url": "https://portal.pl/s", "kind": "portal", "link_pattern": ",oferta,"}).fetch(c))
    assert [o.title for o in out] == ["Specjalista ds. umów", "Asystent prawny"]
    assert all(o.source_kind == "portal" for o in out)


def test_page_without_links_asks_ai(cfg):
    page = "<html><body><p>Kancelaria zatrudni aplikanta adwokackiego. CV na adres biuro@k.pl</p></body></html>"

    class AI:
        def extract_offers(self, text, links, url):
            assert "aplikanta" in text
            return [{"title": "Aplikant adwokacki", "url": url, "location": "Wrocław"}]

    c = ctx(cfg, {"https://k.pl/": page}, llm=AI())
    [o] = PageSource("K", {"url": "https://k.pl/"}).fetch(c)
    assert o.title == "Aplikant adwokacki" and "aplikanta" in o.description


def test_rss_feed(cfg):
    xml = """<rss><channel><item><title>Prawnik - Opole</title><link>https://f/1</link>
      <description>Opis</description><pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>"""
    assert parse_feed(xml)[0]["link"] == "https://f/1"
    [o] = RssSource("f", {"url": "https://f/rss"}).fetch(ctx(cfg, {"https://f/rss": xml}))
    assert o.posted_at.day == 14


def test_build_sources_from_config_and_db(cfg, db):
    import json
    cfg["sources"] = [{"name": "A", "type": "page", "url": "https://a.pl"},
                      {"name": "B", "type": "rss", "url": "https://b.pl/rss", "enabled": False}]
    db.conn.execute("INSERT INTO custom_sources (name, type, kind, params, created_at) VALUES (?,?,?,?,?)",
                    ("C", "greenhouse", "company", json.dumps({"board": "c"}), "2026-01-01"))
    names = [s.name for s in build_sources(cfg, db)]
    assert names == ["A", "C"]
