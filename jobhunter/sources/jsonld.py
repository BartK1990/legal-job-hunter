"""Read schema.org JobPosting data embedded in pages (most career sites and portals have it)."""

from __future__ import annotations

import json
from typing import Iterator

from bs4 import BeautifulSoup

from ..freshness import parse_date
from ..models import RawOffer
from ..text import html_to_text


def _walk(node) -> Iterator[dict]:
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if "JobPosting" in types:
            yield node
        for key in ("@graph", "itemListElement", "item", "mainEntity"):
            if key in node:
                yield from _walk(node[key])


def _name(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "")
    if isinstance(value, list):
        return ", ".join(filter(None, (_name(v) for v in value)))
    return str(value or "")


def _company(job: dict) -> str:
    name = _name(job.get("hiringOrganization"))
    return "" if name.strip().lower() == "confidential" else name  # OLX's word for "not given"


# Some portals (pracuj.pl) leave `description` empty and fill these instead.
_TEXT_FIELDS = (("description", ""), ("responsibilities", "Obowiązki: "), ("qualifications", "Kwalifikacje: "),
                ("experienceRequirements", "Wymagania: "), ("educationRequirements", "Wykształcenie: "),
                ("skills", "Umiejętności: "))


def _text(value) -> str:
    if isinstance(value, list):
        return ", ".join(filter(None, (_text(v) for v in value)))
    if isinstance(value, dict):
        return _text(value.get("description") or value.get("name"))
    return html_to_text(str(value or ""))


def _description(job: dict) -> str:
    parts: list[str] = []
    for key, label in _TEXT_FIELDS:
        text = _text(job.get(key))
        if text and not any(text in p for p in parts):
            parts.append(label + text)
    return "\n".join(parts)


def _location(job: dict) -> str:
    locs = job.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    parts = []
    for loc in locs:
        if not isinstance(loc, dict):
            continue
        addr = loc.get("address") or {}
        if isinstance(addr, str):
            parts.append(addr)
            continue
        bits = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("streetAddress")]
        parts.append(", ".join(str(b) for b in bits if b))
    req = job.get("applicantLocationRequirements")
    if req:
        parts.append(_name(req))
    return "; ".join(p for p in parts if p)


def job_postings(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text() or ""
        try:
            data = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        found.extend(_walk(data))
    return found


def offers_from_html(html: str, page_url: str, source: str, kind: str,
                     last_modified=None) -> list[RawOffer]:
    out = []
    for job in job_postings(html):
        title = html_to_text(str(job.get("title") or job.get("name") or "")).strip()
        if not title:
            continue
        loc_type = str(job.get("jobLocationType") or "").upper()
        out.append(RawOffer(
            title=title,
            url=str(job.get("url") or page_url),
            source=source,
            source_kind=kind,
            company=_company(job),
            location=_location(job),
            description=_description(job),
            posted_at=parse_date(job.get("datePosted")),
            valid_through=parse_date(job.get("validThrough")),
            remote=True if "TELECOMMUTE" in loc_type else None,
            last_modified=last_modified,
        ))
    return out
