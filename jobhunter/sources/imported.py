"""Offers handed to the app as JSON, e.g. found by Claude Code (`jobhunter import offers.json`)."""

from __future__ import annotations

from typing import Iterable
from urllib.parse import urlsplit

from ..freshness import parse_date
from ..models import RawOffer
from ..text import html_to_text
from .base import Context, Source
from .page import clean_url, offer_from_detail

# Job portals by domain, with the name shown in the app.
PORTALS = {
    "pracuj.pl": "Pracuj.pl", "olx.pl": "OLX", "linkedin.com": "LinkedIn", "indeed.com": "Indeed",
    "adzuna.pl": "Adzuna", "jooble.org": "Jooble", "gowork.pl": "GoWork", "praca.pl": "Praca.pl",
    "rocketjobs.pl": "RocketJobs", "justjoin.it": "Just Join IT", "nofluffjobs.com": "No Fluff Jobs",
    "aplikuj.pl": "Aplikuj.pl", "glassdoor.com": "Glassdoor",
}


def _portal(host: str) -> str | None:
    return next((name for p, name in PORTALS.items() if host == p or host.endswith("." + p)), None)


def site_name(url: str | None) -> str:
    """The portal an offer link leads to, or the website's domain when it isn't a known portal."""
    host = (urlsplit(url or "").hostname or "").lower()
    return _portal(host) or host.removeprefix("www.")


def _kind(url: str, given: str) -> str:
    if _portal((urlsplit(url).hostname or "").lower()):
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
