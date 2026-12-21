import json

from jobhunter.llm import Judge
from jobhunter.models import RawOffer
from jobhunter.pipeline import Scanner
from jobhunter.sources.base import Source

from .conftest import FakeClaude, FakeFetcher, days_ago


class ListSource(Source):
    type = "test"

    def __init__(self, name, offers, kind="portal"):
        super().__init__(name, {"kind": kind})
        self.offers = offers

    def fetch(self, ctx):
        for o in self.offers:
            o.source, o.source_kind = self.name, self.kind
            yield o


def raw(title, url, company="Kancelaria Nowak", location="Wrocław", description="Praca w zespole prawnym.", **kw):
    return RawOffer(title=title, url=url, source="", company=company, location=location,
                    description=description, **kw)


def scanner(cfg, db, judge=None):
    return Scanner(cfg, db, judge=judge, fetcher=FakeFetcher({}), log=lambda m: None)


def test_scan_filters_by_role_and_distance_and_keeps_remote(cfg, db):
    s = scanner(cfg, db)
    s.scan([ListSource("portal", [
        raw("Młodszy prawnik", "https://p/1"),
        raw("Magazynier", "https://p/2"),
        raw("Prawnik", "https://p/3", location="Warszawa"),
        raw("Prawnik - praca zdalna", "https://p/4", location="Warszawa"),
        raw("Paralegal", "https://p/5", location="Opole"),
    ])])
    titles = sorted(r["title"] for r in db.q("SELECT title FROM offers"))
    assert titles == ["Młodszy prawnik", "Paralegal", "Prawnik - praca zdalna"]
    remote = db.one("SELECT * FROM offers WHERE url = 'https://p/4'")
    assert remote["work_mode"] == "remote"


def test_same_offer_on_portal_and_company_site_is_one_offer(cfg, db):
    s = scanner(cfg, db)
    s.scan([
        ListSource("pracuj", [raw("Młodszy Prawnik (k/m)", "https://pracuj/1", company="Kancelaria Nowak sp.k.")]),
        ListSource("nowak.pl", [raw("Młodszy prawnik", "https://nowak/kariera/1", company="Nowak")], kind="company"),
        ListSource("only-own", [raw("Aplikant radcowski", "https://kowalski/1", company="Kowalski")], kind="company"),
    ])
    rows = db.q("SELECT * FROM offers ORDER BY id")
    assert len(rows) == 2
    assert len(db.sightings(rows[0]["id"])) == 2
    assert rows[0]["own_site_only"] == 0 and rows[1]["own_site_only"] == 1


def test_freshness_from_source_text_or_first_seen(cfg, db):
    from jobhunter.freshness import parse_date
    s = scanner(cfg, db)
    s.scan([ListSource("x", [
        raw("Prawnik A", "https://a", posted_at=parse_date(days_ago(3))),
        raw("Prawnik B", "https://b", company="B", description=f"Opublikowano: {days_ago(10)} r."),
        raw("Prawnik C", "https://c", company="C"),
        raw("Prawnik D", "https://d", company="D", description="Aplikuj do 01.01.2020"),
    ])])
    get = lambda u: db.one("SELECT * FROM offers WHERE url = ?", (u,))
    assert get("https://a")["posted_source"] == "source"
    assert get("https://b")["posted_source"] == "text"
    assert get("https://c")["posted_source"] == "first-seen"
    assert get("https://d")["expired"] == 1


def test_ai_verdict_is_applied_and_cached(cfg, db):
    def answer(req):
        assert req["model"] == "claude-haiku-5-5"
        assert req["output_config"]["format"]["type"] == "json_schema"
        assert req["thinking"] == {"type": "disabled"}
        ids = [int(x.split('"')[0]) for x in req["messages"][0]["content"].split('<offer id="')[1:]]
        out = []
        for i in ids:
            title = db.offer(i)["title"]
            legal = "Doradca" not in title
            out.append({"id": i, "is_job_offer": True, "is_legal_role": legal, "relevance": 9 if legal else 1,
                        "experience_required": "none", "fits_beginner": True, "work_mode": "onsite",
                        "city": "Wrocław", "trend_area": "privacy / GDPR", "posted_date": days_ago(1),
                        "deadline": "", "expired": False, "summary": "Praca dla absolwenta.", "why": "junior"})
        return {"offers": out}

    claude = FakeClaude(answer)
    judge = Judge(cfg, db, client=claude, log=lambda m: None)
    s = scanner(cfg, db, judge)
    offers = [raw("Specjalista ds. RODO", "https://r/1"),
              raw("Doradca klienta - umowy leasingu", "https://r/2", company="Leasing",
                  description="Sprzedaż umów leasingu klientom firmowym.")]
    s.scan([ListSource("x", offers)])
    good = db.one("SELECT * FROM offers WHERE url = 'https://r/1'")
    bad = db.one("SELECT * FROM offers WHERE url = 'https://r/2'")
    assert good["relevance"] == 9 and good["level"] == "junior" and good["posted_source"] == "ai"
    assert "privacy / GDPR" in json.loads(good["tags"])
    assert bad["status"] == "hidden" and bad["hidden_reason"] == "AI: not a legal role"
    assert good["score"] > bad["score"]
    assert len(claude.requests) == 1
    usage = db.one("SELECT COUNT(*) AS n, SUM(cost_usd) AS c FROM llm_usage")
    assert usage["n"] == 1 and 0 < usage["c"] < 0.01

    # unchanged offers are not judged again; a new scanner reuses the cached answer
    db.update_offer(good["id"], llm_hash=None)
    scanner(cfg, db, Judge(cfg, db, client=claude, log=lambda m: None)).run_ai()
    assert len(claude.requests) == 1


def test_ai_budget_cap_and_missing_credentials(cfg, db):
    cfg["llm"]["max_calls_per_scan"] = 1
    cfg["llm"]["batch_size"] = 1
    claude = FakeClaude(lambda req: {"offers": []})
    judge = Judge(cfg, db, client=claude, log=lambda m: None)
    scanner(cfg, db, judge).scan([ListSource("x", [raw("Prawnik", "https://1"), raw("Aplikant", "https://2", company="Z")])])
    assert len(claude.requests) == 1

    broken = Judge(cfg, db, client=claude, log=lambda m: None)
    broken.disabled_reason = "no key"
    s = scanner(cfg, db, broken)
    assert s.run_ai() == 0  # rules-only scan still works


def test_check_links_marks_closed_offers(cfg, db):
    s = scanner(cfg, db)
    s.scan([ListSource("x", [raw("Prawnik", "https://gone"), raw("Aplikant", "https://closed", company="Q"),
                             raw("Paralegal", "https://open", company="W")])])
    s.fetcher = FakeFetcher({"https://closed": "<p>Ta oferta jest już nieaktualna</p>",
                             "https://open": "<p>Aplikuj teraz</p>"})
    assert s.check_links()["closed"] == 2
    assert db.one("SELECT expired FROM offers WHERE url = 'https://open'")["expired"] == 0


def test_scan_without_any_api_key_falls_back_to_rules(cfg, db, monkeypatch):
    """The real SDK client is built without a key and only complains when it is used."""
    import anthropic

    def no_credentials(**kwargs):
        raise TypeError('"Could not resolve authentication method. Expected one of api_key, ..."')

    claude = FakeClaude(lambda req: {})
    claude.create = no_credentials
    monkeypatch.setattr(anthropic, "Anthropic", lambda: claude)
    monkeypatch.setattr("jobhunter.claude_code.find_claude", lambda: None)
    log = []
    s = scanner(cfg, db, Judge(cfg, db, log=log.append))
    s.scan([ListSource("x", [raw("Młodszy prawnik", "https://1")])])
    offer = db.one("SELECT * FROM offers")
    assert offer["relevance"] is None and offer["score"] > 0
    assert any("no Anthropic sign-in or API key" in line for line in log)
