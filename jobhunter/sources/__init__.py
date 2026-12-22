"""Source registry: build sources from config.yaml and the ones added in the web UI."""

from __future__ import annotations

import json
import re

from .ats import Greenhouse, Lever, Recruitee, SmartRecruiters, Workable
from .base import Context, Source
from .feeds import AdzunaSource, BraveSearchSource, RssSource
from .linkedin_mail import LinkedInMailSource, saved_mailbox
from .page import PageSource
from .portals import OlxSource, PracujSource, is_olx_search, is_pracuj_search

TYPES: dict[str, type[Source]] = {
    cls.type: cls
    for cls in (PageSource, PracujSource, OlxSource, RssSource, AdzunaSource, BraveSearchSource,
                LinkedInMailSource, Greenhouse, Lever, Recruitee, SmartRecruiters, Workable)
}

__all__ = ["Context", "Source", "TYPES", "build_sources", "detect"]


def detect(url: str) -> tuple[str, dict]:
    """Guess the source type and its parameters from a careers URL a user pastes."""
    u = url.strip()
    m = re.search(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", u)
    if m:
        return "greenhouse", {"board": m.group(1)}
    m = re.search(r"jobs\.(eu\.)?lever\.co/([\w.-]+)", u)
    if m:
        return "lever", {"company_id": m.group(2), "eu": bool(m.group(1))}
    m = re.search(r"https?://([\w-]+)\.recruitee\.com", u)
    if m:
        return "recruitee", {"company_id": m.group(1)}
    m = re.search(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)", u)
    if m:
        return "smartrecruiters", {"company_id": m.group(1)}
    m = re.search(r"apply\.workable\.com/([\w-]+)", u)
    if m:
        return "workable", {"company_id": m.group(1)}
    if is_pracuj_search(u):
        return "pracuj", {"url": u}
    if is_olx_search(u):
        return "olx", {"url": u}
    if re.search(r"(\.rss|\.xml|/feed/?|/rss/?)(\?|$)", u):
        return "rss", {"url": u}
    return "page", {"url": u}


def build_sources(cfg: dict, db=None) -> list[Source]:
    out: list[Source] = []
    entries = [dict(e) for e in cfg.get("sources", []) or []]
    if db is not None:
        for row in db.q("SELECT * FROM custom_sources WHERE enabled = 1"):
            params = json.loads(row["params"])
            params.update({"name": row["name"], "type": row["type"], "kind": row["kind"]})
            entries.append(params)
    mailbox = saved_mailbox(db)
    if mailbox and not any(e.get("type") == LinkedInMailSource.type for e in entries):
        entries.append({"name": "LinkedIn job alerts", "type": LinkedInMailSource.type})
    for entry in entries:
        if entry.get("enabled") is False:
            continue
        kind = entry.get("type", "page")
        cls = TYPES.get(kind)
        if not cls:
            raise ValueError(f"unknown source type {kind!r} in {entry}")
        name = entry.get("name") or f"{kind}: {entry.get('url') or entry.get('company_id') or entry.get('board')}"
        source = cls(name, entry)
        if mailbox and isinstance(source, LinkedInMailSource):
            source.mailbox = mailbox
        out.append(source)
    return out
