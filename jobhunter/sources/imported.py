"""Offers handed to the app as JSON, e.g. found by Claude Code (`jobhunter import offers.json`)."""

from __future__ import annotations

from typing import Iterable
from urllib.parse import urlsplit

from ..freshness import parse_date
from ..models import RawOffer
from ..text import html_to_text
from .base import Context, Source
from .page import clean_url, offer_from_detail

PORTALS = ("pracuj.pl", "olx.pl", "linkedin.com", "indeed.com", "adzuna.pl", "jooble.org", "gowork.pl",
           "praca.pl", "rocketjobs.pl", "justjoin.it", "nofluffjobs.com", "aplikuj.pl", "glassdoor.com")


def _kind(url: str, given: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if any(host == p or host.endswith("." + p) for p in PORTALS):
        return "portal"
    return given if given in ("portal", "company", "search") else "search"


class ImportedSource(Source):
    type = "import"
    default_kind = "search"

    def __init__(self, items: list, name: str = "Claude Code"):
        super().__init__(name, {})
        if isinstance(items, dict):
            items = items.get("offers")
        if not isinstance(items, list):
            raise ValueError('expected a JSON list of offers, or {"offers": [...]}')
        self.items = items

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        for n, item in enumerate(self.items, 1):
            get = lambda key: str((item if isinstance(item, dict) else {}).get(key) or "").strip()  # noqa: B023,E731
            title, url = html_to_text(get("title")), clean_url(get("url"))
            if not title or urlsplit(url).scheme not in ("http", "https"):
                ctx.log(f"  ! entry {n} skipped: needs a title and an http(s) url")
                continue
            kind = _kind(url, get("kind"))
            description = html_to_text(get("description"))
            given = RawOffer(title=title, url=url, source=self.name, source_kind=kind,
                             company=get("company"), location=get("location"), description=description,
                             posted_at=parse_date(get("posted_date")), valid_through=parse_date(get("deadline")),
                             remote=True if isinstance(item, dict) and item.get("remote") is True else None)
            if description:
                yield given
                continue
            try:  # no text given: read the offer page itself
                yield from offer_from_detail(ctx, url, title, self.name, kind, given.company, given.location)
            except Exception as exc:  # noqa: BLE001
                ctx.log(f"  ! {url}: {exc}")
                yield given
