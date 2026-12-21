"""How fresh is an offer? Best evidence wins:

1. a publication date the source gives (API field, schema.org datePosted)
2. a date written in the offer text next to "opublikowano", "dodano", "posted" ...
3. relative phrases: "3 dni temu", "wczoraj", "2 days ago"
4. the page's HTTP Last-Modified header
5. when this app first saw the offer
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .text import fold

UTC = timezone.utc

_POSTED_WORDS = r"(opublikowan\w*|data publikacji|dodan\w*|data dodania|published|posted|date posted|od dnia)"
_DEADLINE_WORDS = (r"(wazn\w* do|aktualn\w* do|do dnia|termin\w*( skladania)?( aplikacji| ofert| zgloszen)?|"
                   r"aplikuj do|zgloszenia do|oferty do|valid until|valid through|deadline|apply by|closing date)")
_DATE = r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})|(\d{4})-(\d{2})-(\d{2})"
_MONTHS = {
    "stycznia": 1, "lutego": 2, "marca": 3, "kwietnia": 4, "maja": 5, "czerwca": 6, "lipca": 7,
    "sierpnia": 8, "wrzesnia": 9, "pazdziernika": 10, "listopada": 11, "grudnia": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
    "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_WORD_DATE = r"(\d{1,2}) (" + "|".join(_MONTHS) + r") (\d{4})"


def now() -> datetime:
    return datetime.now(UTC)


def parse_date(value) -> datetime | None:
    """Parse ISO strings, epoch millis/seconds and common Polish/English formats."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        secs = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(secs, UTC)
    s = str(value).strip()
    if s.isdigit():
        return parse_date(int(s))
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        pass
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z", "%d.%m.%Y", "%Y/%m/%d"):
        try:
            d = datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=UTC)
        except ValueError:
            continue
    found = _dates_in(fold(s))
    return found[0][1] if found else None


def _mk(y: int, m: int, d: int) -> datetime | None:
    try:
        return datetime(y, m, d, tzinfo=UTC)
    except ValueError:
        return None


def _dates_in(text: str) -> list[tuple[int, datetime]]:
    out = []
    for m in re.finditer(_DATE, text):
        if m.group(3):
            dt = _mk(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        else:
            dt = _mk(int(m.group(4)), int(m.group(5)), int(m.group(6)))
        if dt:
            out.append((m.start(), dt))
    for m in re.finditer(_WORD_DATE, text):
        dt = _mk(int(m.group(3)), _MONTHS[m.group(2)], int(m.group(1)))
        if dt:
            out.append((m.start(), dt))
    return sorted(out)


def _near(text: str, words: str, window: int = 40) -> datetime | None:
    dates = _dates_in(text)
    for m in re.finditer(words, text):
        for pos, dt in dates:
            if m.end() <= pos <= m.end() + window:
                return dt
    return None


def relative_posted(text: str, ref: datetime) -> datetime | None:
    t = fold(text)
    if re.search(r"\b(dzisiaj|dzis|today|just posted|przed chwila)\b", t):
        return ref
    if re.search(r"\b(wczoraj|yesterday)\b", t):
        return ref - timedelta(days=1)
    m = re.search(r"\b(\d{1,3})\s*(dni|dnia|days?)\s*(temu|ago)\b", t)
    if m:
        return ref - timedelta(days=int(m.group(1)))
    m = re.search(r"\b(\d{1,2})\s*(tygodni\w*|tydzien|weeks?)\s*(temu|ago)\b", t)
    if m:
        return ref - timedelta(weeks=int(m.group(1)))
    m = re.search(r"\b(\d{1,2})\s*(miesiac\w*|months?)\s*(temu|ago)\b", t)
    if m:
        return ref - timedelta(days=30 * int(m.group(1)))
    return None


def dates_from_text(text: str, ref: datetime | None = None) -> tuple[datetime | None, datetime | None]:
    """(posted, deadline) found in an offer's text."""
    ref = ref or now()
    t = fold(text)
    posted = _near(t, _POSTED_WORDS) or relative_posted(t, ref)
    deadline = _near(t, _DEADLINE_WORDS)
    if posted and posted > ref + timedelta(days=1):
        posted = None  # a "posted" date in the future is a misread
    return posted, deadline


def best_posted(source_posted: datetime | None, text_posted: datetime | None,
                last_modified: datetime | None, first_seen: datetime) -> tuple[datetime, str]:
    """Pick the most trustworthy publication date and say where it came from."""
    if source_posted:
        return source_posted, "source"
    if text_posted:
        return text_posted, "text"
    if last_modified and last_modified <= first_seen:
        return last_modified, "last-modified"
    return first_seen, "first-seen"


def age_days(posted: datetime | None, ref: datetime | None = None) -> int | None:
    if not posted:
        return None
    ref = ref or now()
    return max(0, (ref - posted).days)


def label(days: int | None) -> str:
    if days is None:
        return "unknown"
    if days <= 3:
        return "fresh"
    if days <= 14:
        return "recent"
    if days <= 30:
        return "aging"
    return "old"


EXPIRED_PHRASES = [
    "oferta wygasla", "oferta nieaktualna", "ogloszenie nieaktualne", "ogloszenie wygaslo",
    "oferta zostala zakonczona", "rekrutacja zostala zakonczona", "rekrutacja zakonczona",
    "ta oferta jest juz nieaktualna", "oferta archiwalna", "no longer available",
    "no longer accepting applications", "position has been filled", "job is closed",
    "this job has expired", "job posting has expired", "this position is closed",
]


def looks_expired(text: str) -> bool:
    t = fold(text)
    return any(p in t for p in EXPIRED_PHRASES)
