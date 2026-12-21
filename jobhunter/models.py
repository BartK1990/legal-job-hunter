"""Plain data objects passed between sources, rules and storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class RawOffer:
    """One job offer as a source found it, before rules, dedup and AI."""

    title: str
    url: str
    source: str  # name of the source that found it
    source_kind: str = "portal"  # portal | company | search
    company: str = ""
    location: str = ""
    description: str = ""
    posted_at: datetime | None = None
    valid_through: datetime | None = None
    remote: bool | None = None  # True when the source says so explicitly
    last_modified: datetime | None = None  # HTTP Last-Modified of the offer page
    extra: dict = field(default_factory=dict)
