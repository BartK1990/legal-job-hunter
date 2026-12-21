import json
import subprocess

import pytest

from jobhunter import claude_code
from jobhunter.__main__ import main
from jobhunter.geo import find_known_towns
from jobhunter.llm import Judge
from jobhunter.sources.imported import ImportedSource
from jobhunter.sources.jsonld import offers_from_html
from jobhunter.sources.page import clean_url

from .conftest import job, jsonld_page
from .test_pipeline import ListSource, raw, scanner


def verdict(i):
    return {"id": i, "is_job_offer": True, "is_legal_role": True, "relevance": 9, "experience_required": "junior",
            "fits_beginner": True, "work_mode": "onsite", "city": "Wrocław", "trend_area": "", "posted_date": "",
            "deadline": "", "expired": False, "summary": "Praca.", "why": "ok"}


@pytest.fixture
def fake_cli(monkeypatch):
    calls = []
    reply = {"is_error": False, "subtype": "success", "structured_output": {"offers": [verdict(1), verdict(2)]},
             "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1500, "output_tokens": 100}}

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(reply), stderr="")

    monkeypatch.setattr(claude_code.shutil, "which", lambda name: "/bin/claude")
    monkeypatch.setattr(claude_code.subprocess, "run", run)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    return calls, reply


def test_ai_step_through_claude_code(cfg, db, fake_cli):
    calls, _ = fake_cli
    cfg["llm"]["provider"] = "claude-code"
    s = scanner(cfg, db, Judge(cfg, db, log=lambda m: None))
    s.scan([ListSource("x", [raw("Prawnik", "https://1"), raw("Aplikant", "https://2", company="Z")])])
    assert [r["relevance"] for r in db.q("SELECT relevance FROM offers")] == [9, 9]
    (cmd, kw), = calls
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5-5"
    assert cmd[cmd.index("--tools") + 1] == ""  # offer texts are untrusted: no tools
    assert "ANTHROPIC_API_KEY" not in kw["env"]  # otherwise the API would be billed
    usage = db.one("SELECT input_tokens, cost_usd FROM llm_usage")
    assert (usage["input_tokens"], usage["cost_usd"]) == (1502, 0)


def test_auto_uses_claude_code_only_without_api_credentials(cfg, db, fake_cli, monkeypatch):
    import anthropic

    class NoKey:
        def __init__(self):
            self.messages = self

        def create(self, **kw):
            raise TypeError("Could not resolve authentication method")

    monkeypatch.setattr(anthropic, "Anthropic", NoKey)
    judge = Judge(cfg, db, log=lambda m: None)
    scanner(cfg, db, judge).scan([ListSource("x", [raw("Prawnik", "https://1")])])
    assert judge.provider == "claude-code" and judge.calls == 1
    assert db.one("SELECT relevance FROM offers")["relevance"] == 9


def test_claude_code_not_signed_in_stops_ai_but_not_the_scan(cfg, db, fake_cli):
    calls, reply = fake_cli
    reply.update(is_error=True, result="Not logged in · Please run /login")
    cfg["llm"].update(provider="claude-code", batch_size=1)
    judge = Judge(cfg, db, log=lambda m: None)
    scanner(cfg, db, judge).scan([ListSource("x", [raw("Prawnik", "https://1"), raw("Aplikant", "https://2", company="Z")])])
    assert len(calls) == 1 and "/login" in judge.disabled_reason
    assert all(r["score"] > 0 for r in db.q("SELECT score FROM offers"))


def test_import_offers(cfg, db):
    log = []
    s = scanner(cfg, db)
    s.log = log.append
    s.scan([ImportedSource([
        {"title": "Młodszy prawnik", "url": "https://firma.pl/kariera/1?utm_source=x", "company": "Firma",
         "location": "Wrocław", "description": "Umowy i RODO", "posted_date": "2026-12-01", "kind": "company"},
        {"title": "Prawnik", "url": "https://www.pracuj.pl/1", "location": "Wrocław", "description": "x", "kind": "company"},
        {"title": "Prawnik", "url": "javascript:alert(1)"},
        "nonsense",
    ])])
    rows = db.q("SELECT * FROM offers ORDER BY id")
    assert [r["url"] for r in rows] == ["https://firma.pl/kariera/1", "https://www.pracuj.pl/1"]
    assert [r["own_site_only"] for r in rows] == [1, 0]
    assert rows[0]["posted_at"].startswith("2026-1") and rows[0]["posted_source"] == "source"
    assert sum("skipped" in line for line in log) == 2


def test_import_command_reports_a_bad_file(tmp_path, capsys):
    config = tmp_path / "c.yaml"
    config.write_text(f"data_dir: {json.dumps(str(tmp_path))}\n")
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    assert main(["--config", str(config), "import", str(bad)]) == 1
    assert "Cannot import" in capsys.readouterr().err


def test_street_names_are_not_towns():
    names = lambda text: [t[0] for t in find_known_towns(text)]
    assert names("Wrocław, dolnośląskie, Oławska 17") == ["Wrocław"]
    assert names("Wrocław, ul. Brzeska 5") == ["Wrocław"]
    assert names("w Brzegu") == ["Brzeg"]


def test_olx_placeholder_company_and_tracking_links():
    offer, = offers_from_html(jsonld_page(job("Prawnik", company="confidential")), "https://olx/1", "olx", "portal")
    assert offer.company == ""
    assert clean_url("https://olx.pl/1.html?search_reason=search%7Corganic#a") == "https://olx.pl/1.html"
    assert clean_url("https://x.pl/job?id=5&utm_source=a") == "https://x.pl/job?id=5"


def test_duties_and_requirements_are_read_when_description_is_empty():
    data = job("Prawnik")
    data.update(description=None, responsibilities="opiniowanie umów", experienceRequirements=["RODO", "KSH"])
    offer, = offers_from_html(jsonld_page(data), "https://p/1", "pracuj", "portal")
    assert offer.description == "Obowiązki: opiniowanie umów\nWymagania: RODO, KSH"
