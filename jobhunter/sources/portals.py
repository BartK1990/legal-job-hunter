"""The two big Polish job portals, read through the structured data they publish.

Both take `url`: a search built on the site in a browser, pasted as it is.

pracuj   The result list is JSON inside the search page. It has the dates, the work modes and a
         short text, so only offers that look legal are opened for the full text.
olx      The search page carries whole offers as JSON, 40 at a time, so no offer page is opened.
         (OLX also has an offers API, but its firewall refuses it to this app; the pages are allowed.)
"""

from __future__ import annotations

import json
import re
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from ..freshness import parse_date
from ..geo import find_known_towns
from ..models import RawOffer
from ..text import clip, html_to_text
from .ats import page_ok
from .base import Context, Source
from .jsonld import offers_from_html

PAGE_SIZE = 50


def is_pracuj_search(url: str) -> bool:
    parts = urlsplit(url)
    return parts.netloc in ("www.pracuj.pl", "pracuj.pl") and parts.path.startswith("/praca") \
        and ",oferta," not in parts.path


def is_olx_search(url: str) -> bool:
    parts = urlsplit(url)
    return parts.netloc in ("www.olx.pl", "olx.pl") and re.match(r"/praca(/|$)", parts.path) is not None


def _page_url(url: str, key: str, page_no: int) -> str:
    """The address of one result page, whichever page the pasted address was on."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key]
    if page_no > 1:
        query.append((key, str(page_no)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, safe="[]"), ""))


class PracujSource(Source):
    type = "pracuj"
    default_kind = "portal"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        budget = int(self.params.get("max_details") or ctx.cfg["rules"]["max_detail_pages_per_source"])
        texts: dict[str, str] = ctx.stats.setdefault("pracuj_texts", {})  # searches overlap: open once per scan
        for page_no in range(1, int(self.params.get("pages", 3)) + 1):
            page = ctx.fetcher.get(_page_url(self.params["url"], "pn", page_no))
            page_ok(page)
            groups, total = self._results(page.text)
            for group in groups:
                raw = self._offer(group)
                if raw is None:
                    continue
                rr = ctx.rules.judge(raw.title, raw.description, raw.location, raw.remote)
                if rr.legal and not rr.excluded:
                    if raw.url not in texts and budget > 0:
                        budget -= 1
                        texts[raw.url] = self._full_text(ctx, raw.url)
                    full = texts.get(raw.url, "")
                    if len(full) > len(raw.description):
                        raw.description = full
                modes = ", ".join(group.get("workModes") or [])
                if modes:
                    raw.description = f"Tryb pracy: {modes}\n{raw.description}"
                yield raw
            if not groups or page_no * PAGE_SIZE >= total:
                break

    @staticmethod
    def _results(html: str) -> tuple[list[dict], int]:
        script = BeautifulSoup(html, "html.parser").find("script", id="__NEXT_DATA__")
        try:
            queries = json.loads(script.string)["props"]["pageProps"]["dehydratedState"]["queries"]
            data = next(q["state"]["data"] for q in queries if q["queryKey"][0] == "jobOffers")
            return data["groupedOffers"], int(data["groupedOffersTotalCount"])
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
            # An error, not "0 offers": the Sources page must show that the site changed.
            raise RuntimeError("no offer list in the pracuj.pl page (layout changed, or the site "
                               "refused the request)") from exc

    def _offer(self, group: dict) -> RawOffer | None:
        places = group.get("offers") or []
        if not places or not group.get("jobTitle"):
            return None
        location = "; ".join(dict.fromkeys(p["displayWorkplace"] for p in places if p.get("displayWorkplace")))
        extra = {}
        coords = places[0].get("coordinates")
        if len(places) == 1 and coords and not find_known_towns(location):
            extra = {"lat": float(coords["latitude"]), "lon": float(coords["longitude"])}
        return RawOffer(
            title=group["jobTitle"].strip(),
            url=places[0]["offerAbsoluteUri"].split("?")[0],
            source=self.name, source_kind=self.kind,
            company=group.get("companyName") or "",
            location=location,
            description=html_to_text(group.get("jobDescription")),
            posted_at=parse_date(group.get("initialPublicated") or group.get("lastPublicated")),
            valid_through=parse_date(group.get("expirationDate")),
            remote=True if "Praca zdalna" in (group.get("workModes") or []) else None,
            extra=extra,
        )

    @staticmethod
    def _full_text(ctx: Context, url: str) -> str:
        try:
            page = ctx.fetcher.get(url)
            page_ok(page)
            found = offers_from_html(page.text, page.url, "", "")
            return clip(found[0].description, 8000) if found else ""
        except Exception as exc:  # noqa: BLE001 - the list already has the essentials
            ctx.log(f"  ! {url}: {exc}")
            return ""


class OlxSource(Source):
    type = "olx"
    default_kind = "portal"
    _STATE = re.compile(r'window\.__PRERENDERED_STATE__\s*=\s*("(?:[^"\\]|\\.)*")')

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        for page_no in range(1, int(self.params.get("pages", 3)) + 1):
            page = ctx.fetcher.get(_page_url(self.params["url"], "page", page_no))
            page_ok(page)
            ads, total_pages = self._results(page.text)
            for ad in ads:
                yield self._offer(ad)
            if not ads or page_no >= total_pages:
                break

    @classmethod
    def _results(cls, html: str) -> tuple[list[dict], int]:
        try:
            state = json.loads(json.loads(cls._STATE.search(html).group(1)))  # JSON inside a JS string
            listing = state["listing"]["listing"]
            return listing["ads"], int(listing["totalPages"])
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("no offer list in the OLX page (layout changed, or the site "
                               "refused the request)") from exc

    def _offer(self, ad: dict) -> RawOffer:
        params = {p["key"]: p for p in ad.get("params") or []}
        place = ad.get("location") or {}
        location = ", ".join(place[k] for k in ("cityName", "regionName") if place.get(k))
        point = ad.get("map") or {}
        extra = {}
        if point.get("lat") is not None and point.get("lon") is not None and not find_known_towns(location):
            extra = {"lat": float(point["lat"]), "lon": float(point["lon"])}
        modes = params.get("workplace", {}).get("normalizedValue") or []
        facts = []
        if mode := params.get("workplace", {}).get("value"):
            # OLX's wording for on-site work is not one the work-mode rules know.
            facts.append("Tryb pracy: " + mode.replace("W siedzibie firmy", "Praca stacjonarna"))
        if experience := params.get("experience", {}).get("value"):
            facts.append(f"Doświadczenie: {experience}")
        return RawOffer(
            title=(ad.get("title") or "").strip(),
            url=(ad.get("url") or "").split("?")[0],
            source=self.name, source_kind=self.kind,
            company=(ad.get("user") or {}).get("company_name") or "",
            location=location,
            description=clip("\n".join(facts + [html_to_text(ad.get("description"))]), 8000),
            # The last renewal: OLX shows this date too. Some ads are renewed monthly for years.
            posted_at=parse_date(ad.get("lastRefreshTime") or ad.get("createdTime")),
            valid_through=parse_date(ad.get("validToTime")),
            remote=True if "remote_work_possibility" in modes else None,
            extra=extra,
        )
