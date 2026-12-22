import json

import pytest

from jobhunter.pipeline import Scanner
from jobhunter.rules import Rules
from jobhunter.sources import Context, detect
from jobhunter.sources.portals import OlxSource, PracujSource

from .conftest import FakeFetcher, days_ago, job, jsonld_page

SEARCH = "https://www.pracuj.pl/praca/prawnik;kw/olawa;wp?rd=100"
OFFER = "https://www.pracuj.pl/praca/{},oferta,{}"


def ctx(cfg, fetcher):
    return Context(cfg=cfg, fetcher=fetcher, rules=Rules(cfg), log=lambda m: None)


def group(title, oid, modes=("Praca stacjonarna",), places=("Wrocław",), coordinates=None):
    return {"jobTitle": title, "companyName": "Kancelaria Nowak", "jobDescription": "Krótki opis...",
            "initialPublicated": days_ago(3) + "T10:00:00.097Z", "lastPublicated": days_ago(1) + "T10:00:00Z",
            "expirationDate": "2099-01-20T22:59:59Z", "workModes": list(modes),
            "offers": [{"offerAbsoluteUri": OFFER.format("x", oid) + "?s=1", "displayWorkplace": p,
                        "coordinates": coordinates} for p in places]}


def listing(*groups, total=None):
    data = {"groupedOffers": list(groups), "groupedOffersTotalCount": total or len(groups)}
    state = {"props": {"pageProps": {"dehydratedState": {"queries": [
        {"queryKey": ["mainCounterJobOffers"], "state": {"data": {"offersCount": 1}}},
        {"queryKey": ["jobOffers", {}], "state": {"data": data}}]}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(state)}</script></html>'


def test_pracuj_opens_only_legal_offers(cfg):
    long_text = "Przygotowywanie umów i pism procesowych. " * 5
    f = FakeFetcher({SEARCH: listing(group("Młodszy prawnik", 1), group("Senior Project Manager (SRE)", 2)),
                     OFFER.format("x", 1): jsonld_page(job("Młodszy prawnik", description=long_text))})
    c = ctx(cfg, f)
    lawyer, manager = PracujSource("P", {"url": SEARCH}).fetch(c)
    assert lawyer.url == OFFER.format("x", 1) and lawyer.company == "Kancelaria Nowak"
    assert "pism procesowych" in lawyer.description and lawyer.source_kind == "portal"
    assert lawyer.posted_at.strftime("%Y-%m-%d") == days_ago(3) and lawyer.valid_through.year == 2099
    assert lawyer.remote is None and "Krótki opis" in manager.description
    assert f.calls == [SEARCH, OFFER.format("x", 1)]
    list(PracujSource("P2", {"url": SEARCH}).fetch(c))  # an overlapping search in the same scan
    assert f.calls.count(OFFER.format("x", 1)) == 1


def test_pracuj_work_modes_and_places(cfg):
    f = FakeFetcher({SEARCH: listing(
        group("Prawnik", 1, ["Praca stacjonarna", "Praca zdalna"], ["Warszawa", "Wrocław, Krzyki"]),
        group("Prawnik", 2, ["Praca hybrydowa"], ["Wrocław, Krzyki"], {"latitude": 51.1, "longitude": 17.0}),
        group("Prawnik", 3, places=["Nieznana Wólka"], coordinates={"latitude": 51.0, "longitude": 17.2}))})
    remote, hybrid, village = PracujSource("P", {"url": SEARCH}).fetch(ctx(cfg, f))  # offer pages give 404
    assert remote.remote is True and remote.location == "Warszawa; Wrocław, Krzyki"
    assert Rules(cfg).judge(hybrid.title, hybrid.description, hybrid.location, hybrid.remote).work_mode == "hybrid"
    assert hybrid.extra == {}  # a known town keeps its plain name, so duplicates still match
    assert village.extra == {"lat": 51.0, "lon": 17.2}
    assert "Krótki opis" in village.description


def test_pracuj_reads_further_pages(cfg):
    f = FakeFetcher({SEARCH: listing(group("Kierowca", 1), total=60),
                     SEARCH + "&pn=2": listing(group("Magazynier", 2), total=60)})
    assert [o.title for o in PracujSource("P", {"url": SEARCH}).fetch(ctx(cfg, f))] == ["Kierowca", "Magazynier"]
    assert f.calls == [SEARCH, SEARCH + "&pn=2"]


@pytest.mark.parametrize("html", ["<html>Just a moment...</html>",
                                  '<script id="__NEXT_DATA__">{"props": {}}</script>'])
def test_pracuj_changed_page_is_an_error_not_zero_offers(cfg, html):
    with pytest.raises(RuntimeError, match="no offer list"):
        list(PracujSource("P", {"url": SEARCH}).fetch(ctx(cfg, FakeFetcher({SEARCH: html}))))


OLX = "https://www.olx.pl/praca/wroclaw/q-prawnik/?search[dist]=100"


def ad(title, workplace="on_site", city="Wrocław", company="Droids"):
    return {"title": title, "url": "https://www.olx.pl/oferta/praca/x-ID1.html?reason=x",
            "createdTime": "2024-12-09T04:37:10+01:00", "lastRefreshTime": days_ago(5) + "T10:00:00+01:00",
            "validToTime": "2099-01-06T16:56:14+01:00", "description": '<p class="a">Obsługa <b>prawna</b></p>',
            "user": {"name": "Jan", "company_name": company}, "map": {"lat": 51.6, "lon": 17.8},
            "location": {"cityName": city, "regionName": "Dolnośląskie"},
            "params": [{"key": "workplace", "value": "W siedzibie firmy", "normalizedValue": [workplace]},
                       {"key": "experience", "value": "Bez doświadczenia", "normalizedValue": "exp_no"}]}


def olx_page(*ads, pages=1):
    state = json.dumps({"listing": {"listing": {"ads": list(ads), "totalPages": pages}}})
    return f"<script>window.__CFG__= {{}};\n window.__PRERENDERED_STATE__= {json.dumps(state)};\n window.x=\"y\";</script>"


def test_olx_reads_offers_from_the_search_page(cfg):
    f = FakeFetcher({OLX: olx_page(ad("Prawnik"), ad("Radca", "remote_work_possibility", "Mała Wieś", ""))})
    a, b = OlxSource("O", {"url": OLX}).fetch(ctx(cfg, f))
    assert a.url.endswith("ID1.html") and a.company == "Droids" and a.location == "Wrocław, Dolnośląskie"
    assert "Obsługa prawna" in a.description and "Bez doświadczenia" in a.description
    assert Rules(cfg).judge(a.title, a.description, a.location, a.remote).work_mode == "onsite"
    assert a.remote is None and a.extra == {} and a.source_kind == "portal"
    assert a.posted_at.strftime("%Y-%m-%d") == days_ago(5) and a.valid_through.year == 2099
    assert b.remote is True and b.company == "" and b.extra == {"lat": 51.6, "lon": 17.8}
    assert f.calls == [OLX]


def test_olx_reads_further_pages_up_to_the_limit(cfg):
    f = FakeFetcher({OLX: olx_page(ad("A"), pages=9), OLX + "&page=2": olx_page(ad("B"), pages=9)})
    source = OlxSource("O", {"url": OLX + "&page=4", "pages": 2})
    assert [o.title for o in source.fetch(ctx(cfg, f))] == ["A", "B"]


def test_olx_changed_page_is_reported(cfg, db):
    f = FakeFetcher({OLX: "<html>captcha</html>"})
    totals = Scanner(cfg, db, fetcher=f, log=lambda m: None).scan([OlxSource("O", {"url": OLX})])
    assert totals["errors"] == 1
    assert "no offer list" in db.one("SELECT error FROM source_runs")["error"]


def test_pasted_portal_searches_are_recognised():
    assert detect(SEARCH) == ("pracuj", {"url": SEARCH})
    assert detect("https://www.olx.pl/praca/wroclaw/q-prawnik/")[0] == "olx"
    assert detect("https://www.pracuj.pl/praca/prawnik-wroclaw,oferta,1005")[0] == "page"
    assert detect("https://www.olx.pl/oferta/praca/x-ID1.html")[0] == "page"
