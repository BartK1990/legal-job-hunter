"""Feeds and search APIs: RSS/Atom, Adzuna job search, Brave web search."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from typing import Iterable

from ..freshness import parse_date
from ..models import RawOffer
from ..text import html_to_text
from .ats import page_ok
from .base import Context, Source
from .page import offer_from_detail


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_feed(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    items = []
    for el in root.iter():
        name = _strip_ns(el.tag)
        if name not in ("item", "entry"):
            continue
        data = {}
        for child in el:
            key = _strip_ns(child.tag)
            if key == "link":
                data["link"] = child.get("href") or (child.text or "").strip()
            elif key in ("title", "description", "summary", "content", "pubDate", "published", "updated"):
                data.setdefault(key, (child.text or "").strip())
        items.append(data)
    return items


class RssSource(Source):
    type = "rss"
    default_kind = "portal"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        page = ctx.fetcher.get(self.params["url"])
        page_ok(page)
        for item in parse_feed(page.text):
            yield RawOffer(
                title=html_to_text(item.get("title", "")),
                url=item.get("link", ""),
                source=self.name, source_kind=self.kind,
                company=self.params.get("company", ""),
                description=html_to_text(item.get("description") or item.get("summary") or item.get("content") or ""),
                posted_at=parse_date(item.get("pubDate") or item.get("published") or item.get("updated")),
            )


class AdzunaSource(Source):
    """Adzuna's job search API (free key: developer.adzuna.com). Aggregates many Polish boards."""

    type = "adzuna"
    default_kind = "portal"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
        if not (app_id and app_key):
            ctx.log("  - skipped: set ADZUNA_APP_ID and ADZUNA_APP_KEY to use Adzuna")
            return
        for page_no in range(1, int(self.params.get("pages", 2)) + 1):
            params = {
                "app_id": app_id, "app_key": app_key, "results_per_page": 50,
                "max_days_old": self.params.get("max_days_old", 30),
                "content-type": "application/json",
            }
            if self.params.get("what_or"):
                params["what_or"] = self.params["what_or"]
            else:
                params["what"] = self.params.get("what", "prawnik")
            if self.params.get("where"):
                params["where"] = self.params["where"]
                params["distance"] = self.params.get("distance_km", 100)
            page = ctx.fetcher.get(f"https://api.adzuna.com/v1/api/jobs/pl/search/{page_no}",
                                   params=params, check_robots=False)
            page_ok(page)
            results = page.json().get("results", [])
            for job in results:
                extra = {}
                if job.get("latitude") is not None and job.get("longitude") is not None:
                    extra = {"lat": float(job["latitude"]), "lon": float(job["longitude"])}
                yield RawOffer(
                    title=html_to_text(job.get("title", "")),
                    url=job.get("redirect_url", ""),
                    source=self.name, source_kind=self.kind,
                    company=(job.get("company") or {}).get("display_name", ""),
                    location=(job.get("location") or {}).get("display_name", ""),
                    description=html_to_text(job.get("description", "")),
                    posted_at=parse_date(job.get("created")),
                    extra=extra,
                )
            if len(results) < 50:
                break


def brave_key() -> str | None:
    return os.environ.get("BRAVE_API_KEY")


BRAVE_PAGES = 10  # Brave serves result pages 0-9, at most 20 results each


def brave_page(ctx: Context, query: str, page_no: int = 0, freshness: str | None = None) -> tuple[list[dict], bool]:
    """One page of web results, and whether there is another one after it."""
    params = {"q": query, "country": "pl", "search_lang": "pl", "count": 20}
    if page_no:
        params["offset"] = page_no  # counted in pages, not results
    if freshness:
        params["freshness"] = freshness
    page = ctx.fetcher.get("https://api.search.brave.com/res/v1/web/search", params=params,
                           headers={"X-Subscription-Token": brave_key() or "", "Accept": "application/json"},
                           check_robots=False)
    if page_no and page.status == 422:
        return [], False  # Brave won't go this deep for this query
    page_ok(page)
    data = page.json()
    results = (data.get("web") or {}).get("results") or []
    more = (data.get("query") or {}).get("more_results_available", bool(results))
    return results, bool(more) and page_no + 1 < BRAVE_PAGES


def brave_results(ctx: Context, query: str, freshness: str | None = None) -> list[dict]:
    return brave_page(ctx, query, freshness=freshness)[0]


class BraveSearchSource(Source):
    """Finds offers on companies' own websites through Brave Search API (free tier: brave.com/search/api).

    Each result that looks like a legal job is opened and read like any other offer page.
    """

    type = "web_search"
    default_kind = "search"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        if not brave_key():
            ctx.log("  - skipped: set BRAVE_API_KEY to search the open web")
            return
        skip = [s.lower() for s in self.params.get("skip_domains", [])]
        per_query = int(self.params.get("results_per_query", 10))
        for query in self.params.get("queries", []):
            results = brave_results(ctx, query, self.params.get("freshness", "pm"))
            opened = 0
            for res in results:
                url, title = res.get("url", ""), html_to_text(res.get("title", ""))
                if any(d in url.lower() for d in skip):
                    continue
                if not ctx.rules.judge(title, html_to_text(res.get("description", ""))).legal:
                    continue
                if opened >= per_query:
                    break
                opened += 1
                try:
                    yield from offer_from_detail(ctx, url, title, self.name, self.kind)
                except Exception as exc:  # noqa: BLE001
                    ctx.log(f"  ! {url}: {exc}")
