"""Any web page: a company's 'Kariera' page, a law firm's site, or a job portal's search page.

Order of attempts, cheapest first:
1. schema.org JobPosting data in the page;
2. links whose text looks like a legal job (or matches `link_pattern`), each opened for details;
3. only if the page mentions legal work but 1-2 found nothing: ask the AI to list the offers.
"""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from ..freshness import looks_expired
from ..models import RawOffer
from ..text import clip, html_to_text
from .ats import page_ok
from .base import Context, Source
from .jsonld import offers_from_html

_SKIP_HREF = re.compile(r"^(mailto:|tel:|javascript:|#)", re.I)


def clean_url(url: str) -> str:
    """Drop the #fragment and tracking parameters, so one offer always has one address."""
    parts = urlsplit(url.strip())
    query = parts.query
    if "search_reason=" in query or "utm_" in query:
        query = urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                           if k != "search_reason" and not k.startswith("utm_")])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def page_links(html: str, base_url: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if _SKIP_HREF.match(href):
            continue
        url = clean_url(urljoin(base_url, href))
        text = " ".join(a.get_text(" ").split())
        if not text:
            text = a.get("title") or a.get("aria-label") or ""
        if url in seen or not text:
            continue
        seen.add(url)
        out.append((text, url))
    return out


def page_title(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return " ".join(h1.get_text(" ").split())
    if soup.title and soup.title.string:
        return soup.title.string.strip()
    return ""


def offer_from_detail(ctx: Context, url: str, fallback_title: str, source: str, kind: str,
                      company: str = "", location: str = "") -> list[RawOffer]:
    """Open one offer page and read it (JSON-LD first, plain text otherwise)."""
    page = ctx.fetcher.get(url)
    page_ok(page)
    found = offers_from_html(page.text, page.url, source, kind, page.last_modified)
    if found:
        for f in found:
            f.company = f.company or company
            f.location = f.location or location
        return found
    text = html_to_text(page.text)
    title = page_title(page.text) or fallback_title
    if len(title) > 140 or not ctx.rules.judge(title).legal:
        title = fallback_title or title
    return [RawOffer(title=clip(title, 160), url=page.url, source=source, source_kind=kind,
                     company=company, location=location, description=clip(text, 8000),
                     last_modified=page.last_modified,
                     extra={"expired_text": looks_expired(text)})]


class PageSource(Source):
    type = "page"
    default_kind = "company"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        url = self.params["url"]
        company = self.params.get("company", "")
        location = self.params.get("location", "")
        if self.params.get("single"):
            yield from offer_from_detail(ctx, url, self.name, self.name, self.kind, company, location)
            return
        page = ctx.fetcher.get(url)
        page_ok(page)
        found = offers_from_html(page.text, page.url, self.name, self.kind, page.last_modified)
        if found:
            for f in found:
                f.company = f.company or company
                f.location = f.location or location
            yield from found
            return

        pattern = re.compile(self.params["link_pattern"]) if self.params.get("link_pattern") else None
        host = urlsplit(page.url).netloc
        candidates = []
        for text, link in page_links(page.text, page.url):
            if link.rstrip("/") == page.url.rstrip("/"):
                continue
            if pattern:
                if pattern.search(link):
                    candidates.append((text, link))
            elif ctx.rules.judge(text).legal and len(text) <= 160:
                if urlsplit(link).netloc == host or self.params.get("follow_external"):
                    candidates.append((text, link))

        limit = int(self.params.get("max_details") or ctx.cfg["rules"]["max_detail_pages_per_source"])
        if not candidates and ctx.llm is not None:
            text = html_to_text(page.text)
            if ctx.rules.page_looks_legal(text):
                links = page_links(page.text, page.url)
                for item in ctx.llm.extract_offers(text, links, page.url):
                    candidates.append((item["title"], item.get("url") or page.url))
        for text, link in candidates[:limit]:
            if link.rstrip("/") == page.url.rstrip("/"):
                yield RawOffer(title=text, url=link, source=self.name, source_kind=self.kind,
                               company=company, location=location,
                               description=clip(html_to_text(page.text), 4000),
                               last_modified=page.last_modified)
                continue
            try:
                yield from offer_from_detail(ctx, link, text, self.name, self.kind, company, location)
            except Exception as exc:  # noqa: BLE001 - one bad link must not stop the source
                ctx.log(f"  ! {link}: {exc}")
                yield RawOffer(title=text, url=link, source=self.name, source_kind=self.kind,
                               company=company, location=location)
