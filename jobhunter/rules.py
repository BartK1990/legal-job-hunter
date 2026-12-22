"""Free, rule-based judging: is it a legal job, what level, what area, remote or not.

Everything here runs without the AI. The AI only sees offers these rules let through,
which is what keeps a scan cheap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .text import fold

# Keywords are matched on folded text (lowercase, no Polish diacritics) as word prefixes,
# so "prawnik" also matches "prawnika", "prawnikow".
DEFAULT_ROLES = [
    "prawnik", "prawniczk", "prawn", "radca prawny", "radcy prawnego", "adwokat", "aplikant",
    "legal", "lawyer", "attorney", "counsel", "paralegal", "asystent prawny", "asystentka prawna",
    "asystent w kancelarii", "asystentka w kancelarii", "kancelari", "notariu", "notarial",
    "komornik", "komornicz", "referendarz", "asystent sedziego", "sad rejonowy", "sad okregowy",
    "jurist", "law firm", "in-house",
]
DEFAULT_TRENDING = {
    "privacy / GDPR": ["rodo", "gdpr", "ochrony danych", "ochrona danych", "inspektor ochrony danych",
                       "iod", "dpo", "data protection", "privacy"],
    "compliance / AML": ["compliance", "aml", "kyc", "sankcj", "sanction", "przeciwdzialania praniu",
                         "whistleblow", "sygnalist", "anti-money", "anti money", "money laundering",
                         "financial crime"],
    "legal tech / AI": ["legal tech", "legaltech", "ai act", "ai governance", "legal engineer",
                        "legal ai", "ai trainer", "ai tutor", "llm", "e-discovery", "ediscovery",
                        "document review", "legal data", "annotat"],
    "contracts": ["contract", "umow", "kontrakt", "clm", "procurement legal"],
    "legal operations": ["legal operations", "legal ops", "legal project", "legal administrat",
                         "legal support", "legal assistant", "legal analyst", "legal specialist"],
    "ESG / sustainability": ["esg", "sustainability", "csrd", "zrownowazon"],
    "IP / tech law": ["intellectual property", "wlasnosc intelektualn", "ip counsel", "trademark",
                      "znak towarow", "patent", "it law", "prawo nowych technologii", "cyber"],
    "labour / HR law": ["prawo pracy", "employment law", "labour law", "hr legal"],
    "tax": ["doradca podatkowy", "tax advisor", "tax law", "prawo podatkowe", "podatk"],
    "public / courts": ["urzad", "urzedu", "sad ", "sadu", "prokurat", "administracji publicznej",
                        "samorzad"],
}
DEFAULT_JUNIOR = [
    "junior", "mlodszy", "mlodsza", "aplikant", "asystent", "asystentka", "stazyst", "staz",
    "praktyk", "praktykant", "intern", "trainee", "graduate", "absolwent", "student", "entry",
    "bez doswiadczenia", "no experience", "paralegal", "assistant", "pierwsza praca",
]
DEFAULT_SENIOR = [
    "senior", "starszy", "starsza", "partner", "head of", "director", "dyrektor", "kierownik",
    "manager", "lead", "principal", "chief", "general counsel", "10+", "8+ lat", "7+ lat",
    "min. 5 lat", "minimum 5 lat", "5+ years", "5+ lat",
]
DEFAULT_EXCLUDE = [
    "kierowca", "prawo jazdy", "magazynier", "sprzedawca", "kasjer", "operator wozka",
    "programista", "developer", "kucharz", "pielegniar", "monter", "spawacz",
]

# Nearly every ad mentions a contract, a tax, an office or a privacy notice somewhere. In a title these
# areas mean something; in a description alone they don't make a job legal.
WEAK_IN_DESCRIPTION = {"privacy / GDPR", "contracts", "tax", "public / courts"}
# Phrases that only look legal: the type of employment contract, legal cover as a staff benefit,
# and Komorniki, a town (the plural of "komornik" is "komornicy").
_NOT_LEGAL = re.compile(
    r"\bumow\w* (o prac\w+|zleceni\w*|o dzielo|b2b|agencyjn\w*|na zastepstwo|na czas \w+|na okres \w+)"
    r"|\bkontrakt\w* (b2b|menedzersk\w*)|\bb2b kontrakt\w*|\bopiek\w* prawn\w*|\bkomornik(i|ach)\b")

# Points an offer collects. The Rules page shows these too.
ROLE_IN_TITLE, FIELD_IN_TITLE = 5, 4      # per word, at most 2 words each
JUNIOR_POINTS, SENIOR_POINTS = 3, -4

REMOTE_STRONG = [
    "100% zdaln", "w pelni zdaln", "calkowicie zdaln", "tylko zdaln", "fully remote", "full remote",
    "100% remote", "remote-first", "remote first", "praca zdalna z dowolnego", "work from anywhere",
    "z dowolnego miejsca",
]
REMOTE_WEAK = ["zdaln", "remote", "home office", "homeoffice", "praca z domu"]
HYBRID = ["hybryd", "hybrid"]
ONSITE = ["stacjonarn", "on-site", "onsite", "on site", "w biurze", "in office", "in the office"]


def _compile(words: list[str]) -> re.Pattern | None:
    words = [fold(w) for w in words if w and w.strip()]
    if not words:
        return None
    parts = sorted({re.escape(w) for w in words}, key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(" + "|".join(parts) + r")")


def _hits(pattern: re.Pattern | None, text: str) -> list[str]:
    if not pattern or not text:
        return []
    return sorted(set(m.group(1) for m in pattern.finditer(text)))


@dataclass
class RuleResult:
    legal: bool
    score: int
    level: str  # junior | senior | unknown
    work_mode: str  # remote | hybrid | onsite | unknown
    tags: list[str] = field(default_factory=list)
    hits: list[str] = field(default_factory=list)
    excluded: bool = False


class Rules:
    def __init__(self, cfg: dict):
        kw = cfg.get("keywords", {}) or {}
        trending = kw.get("trending") or DEFAULT_TRENDING
        if isinstance(trending, list):  # a flat list from config: one generic tag
            trending = {"trending": trending}
        # the word lists in use, kept readable for the Rules page
        self.words = {
            "roles": kw.get("roles") or DEFAULT_ROLES,
            "junior": kw.get("junior") or DEFAULT_JUNIOR,
            "senior": kw.get("senior") or DEFAULT_SENIOR,
            "exclude": kw.get("exclude") or DEFAULT_EXCLUDE,
        }
        self.trending_words = trending
        self.roles = _compile(self.words["roles"])
        self.trending = {tag: _compile(words) for tag, words in trending.items()}
        self.junior = _compile(self.words["junior"])
        self.senior = _compile(self.words["senior"])
        self.exclude = _compile(self.words["exclude"])
        self.remote_strong = _compile(REMOTE_STRONG)
        self.remote_weak = _compile(REMOTE_WEAK)
        self.hybrid = _compile(HYBRID)
        self.onsite = _compile(ONSITE)

    def work_mode(self, title: str, location: str, description: str, remote_flag: bool | None) -> str:
        head = fold(f"{title} {location}")
        body = fold(description)
        if _hits(self.hybrid, head):
            return "hybrid"
        if remote_flag is True or _hits(self.remote_strong, head) or _hits(self.remote_weak, head):
            return "remote"
        if _hits(self.onsite, head):
            return "onsite"
        if _hits(self.remote_strong, body) and not _hits(self.hybrid, body):
            return "remote"
        if _hits(self.hybrid, body):
            return "hybrid"
        if _hits(self.onsite, body):
            return "onsite"
        return "unknown"

    def judge(self, title: str, description: str = "", location: str = "",
              remote_flag: bool | None = None) -> RuleResult:
        t = _NOT_LEGAL.sub(" ", fold(title))
        d = _NOT_LEGAL.sub(" ", fold(description))
        excluded = bool(_hits(self.exclude, t))
        role_t = _hits(self.roles, t)
        role_d = _hits(self.roles, d)
        tags, trend_t, trend_d = [], [], []
        evidence = len(role_d)  # how clearly the description alone says "legal job"
        for tag, pattern in self.trending.items():
            ht, hd = _hits(pattern, t), _hits(pattern, d)
            if ht or len(hd) >= 2:
                tags.append(tag)
            trend_t += ht
            trend_d += hd
            if tag not in WEAK_IN_DESCRIPTION:
                evidence += len(hd)
        score = ROLE_IN_TITLE * min(len(role_t), 2) + FIELD_IN_TITLE * min(len(trend_t), 2)
        score += min(len(role_d), 3) + min(len(trend_d), 2)
        junior = _hits(self.junior, t)
        senior = _hits(self.senior, t) or _hits(self.senior, d[:600])
        level = "junior" if junior else ("senior" if senior else "unknown")
        if junior:
            score += JUNIOR_POINTS
        elif senior:
            score += SENIOR_POINTS
        legal = (bool(role_t or trend_t) or evidence >= 3) and not excluded
        if excluded:
            score = 0
        return RuleResult(
            legal=legal,
            score=max(score, 0),
            level=level,
            work_mode=self.work_mode(title, location, description, remote_flag),
            tags=tags,
            hits=sorted(set(role_t + trend_t)),
            excluded=excluded,
        )

    def page_looks_legal(self, text: str) -> bool:
        """Cheap gate before asking the AI to read a whole page."""
        f = fold(text)
        return len(_hits(self.roles, f)) + len(_hits(self.trending.get("compliance / AML"), f)) >= 1
