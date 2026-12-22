import pytest

from jobhunter.geo import Geo, find_known_towns
from jobhunter.rules import Rules
from jobhunter.text import fingerprint, fold, html_to_text, normalize_title


def test_fold_strips_polish_letters():
    assert fold("Młodszy PRAWNIK – Wrocław, Łódź") == "mlodszy prawnik – wroclaw, lodz"


def test_html_to_text_drops_scripts():
    assert html_to_text("<p>Hello <b>world</b></p><script>x=1</script>") == "Hello world"


def test_fingerprint_ignores_gender_marks_and_company_forms():
    assert normalize_title("Młodszy prawnik (k/m)") == "mlodszy prawnik"
    assert fingerprint("Młodszy prawnik (k/m)", "Kancelaria Nowak sp.k.") == fingerprint("Mlodszy Prawnik", "Nowak")


def test_rules_recognise_legal_and_trending_roles(cfg):
    r = Rules(cfg)
    assert r.judge("Aplikant radcowski").legal
    assert r.judge("Aplikant radcowski").level == "junior"
    rodo = r.judge("Specjalista ds. RODO")
    assert rodo.legal and "privacy / GDPR" in rodo.tags
    assert "compliance / AML" in r.judge("Junior AML Analyst").tags
    assert r.judge("Senior Legal Counsel").level == "senior"
    assert not r.judge("Kierowca kat. B").legal
    assert not r.judge("Programista Python", "Znajomość prawa jazdy").legal


@pytest.mark.parametrize("title, description", [
    ("Lakiernik (M/K) / Umowa o pracę", "Umowa o pracę, prywatna opieka prawna."),
    ("Przedstawiciel handlowy - umowa zlecenie / kontrakt B2B", ""),
    ("Sprzątanie biur - Komorniki", "Praca w Komornikach."),
    ("Pracownik ochrony", "Klauzula RODO: IOD, ochrony danych osobowych. Dział prawny. Umowy, urząd."),
    ("Księgowa", "Podatki, umowy z klientami, kontakt z urzędami, RODO, kancelaria podatkowa."),
])
def test_rules_ignore_everyday_legal_words(cfg, title, description):
    assert not Rules(cfg).judge(title, description).legal


@pytest.mark.parametrize("title, description", [
    ("Specjalista ds. umów", ""),
    ("Asystent komornika", ""),
    ("Specjalista ds. ochrony danych osobowych", ""),
    ("Anti Money Laundering", ""),
    ("Prawnik - umowa o pracę", ""),
    ("Ekspert ds. imigracyjnych", "Kancelaria szuka osoby do działu prawnego (legal)."),
    ("Analyst", "AML and KYC checks in the compliance team."),
])
def test_rules_keep_legal_work(cfg, title, description):
    assert Rules(cfg).judge(title, description).legal


def test_rules_work_mode(cfg):
    r = Rules(cfg)
    assert r.judge("Prawnik", location="Praca zdalna").work_mode == "remote"
    assert r.judge("Prawnik", location="Wrocław, praca hybrydowa").work_mode == "hybrid"
    assert r.judge("Prawnik", "Oferujemy pracę w 100% zdalną.").work_mode == "remote"
    assert r.judge("Prawnik", "Możliwość pracy zdalnej 2 dni, model hybrydowy").work_mode == "hybrid"
    assert r.judge("Prawnik", location="Wrocław").work_mode == "unknown"


def test_known_towns_with_polish_endings():
    assert [t[0] for t in find_known_towns("praca we Wrocławiu")] == ["Wrocław"]
    assert [t[0] for t in find_known_towns("Oławie")] == ["Oława"]
    assert [t[0] for t in find_known_towns("Brzeg Dolny")] == ["Brzeg Dolny"]
    assert find_known_towns("województwo opolskie") == []


def test_distances_from_olawa(cfg):
    g = Geo(cfg)
    place, km = g.resolve("Wrocław, Krzyki")
    assert place == "Wrocław" and 20 < km < 30
    assert g.resolve("Opole")[1] < 100
    assert g.resolve("Głogów")[1] > 100
    assert g.resolve("Warszawa")[1] > 250


def test_unknown_town_uses_cache_and_skips_network_when_off(cfg, db):
    g = Geo(cfg, db.geocache_get, db.geocache_put)
    db.geocache_put("mala wies", 51.0, 17.3)
    assert g.resolve("Mała Wieś")[1] < 10
    assert g.resolve("Nieznane Miejsce") == (None, None)  # nominatim is off in tests
