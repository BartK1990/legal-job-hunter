"""Text helpers: HTML to text, Polish-aware folding, fingerprints."""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata

from bs4 import BeautifulSoup

_PL_EXTRA = str.maketrans({"ł": "l", "Ł": "l"})
_WS = re.compile(r"\s+")


def fold(text: str | None) -> str:
    """Lowercase, strip diacritics (incl. Polish ł) and collapse whitespace."""
    if not text:
        return ""
    text = text.translate(_PL_EXTRA)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return _WS.sub(" ", text.lower()).strip()


def html_to_text(markup: str | None) -> str:
    """Turn an HTML fragment or page into readable plain text."""
    if not markup:
        return ""
    if "<" not in markup and "&" in markup:
        markup = html.unescape(markup)
    if "<" not in markup:
        return _WS.sub(" ", markup).strip()
    soup = BeautifulSoup(markup, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    text = soup.get_text(" ")
    return _WS.sub(" ", text).strip()


_GENDER = re.compile(r"\(\s*[kmn]\s*(/\s*[kmnx]\s*)*\)|\b[kmn]\s*/\s*[kmnx](\s*/\s*[kmnx])?\b")
_COMPANY_FORMS = re.compile(
    r"\b(sp\.?\s*z\s*o\.?\s*o\.?|sp\.?\s*k\.?|sp\.?\s*j\.?|s\.?\s*a\.?|spolka (komandytowa|jawna|akcyjna)|"
    r"ltd\.?|llp|gmbh|inc\.?|kancelaria|prawna|adwokacka|radcy prawnego|i wspolnicy|group|poland|polska)\b"
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_title(title: str | None) -> str:
    t = fold(title)
    t = _GENDER.sub(" ", t)
    t = _NON_ALNUM.sub(" ", t)
    return _WS.sub(" ", t).strip()


def normalize_company(company: str | None) -> str:
    c = fold(company)
    c = _COMPANY_FORMS.sub(" ", c)
    c = _NON_ALNUM.sub(" ", c)
    return _WS.sub(" ", c).strip()


def fingerprint(title: str | None, company: str | None) -> str:
    key = f"{normalize_title(title)}|{normalize_company(company)}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def clip(text: str | None, limit: int) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"
