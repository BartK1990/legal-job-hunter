"""Find employers' career pages and suggest them as new sources.

Candidates come from offers already stored (the employer's own site), from web search, and from
Claude Code (`jobhunter import-companies`). For each one we look for its careers page. Nothing is
scanned until you press "Add" on the Sources page.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Callable
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .db import DB, from_iso, iso
from .fetch import Blocked, Fetcher
from .freshness import now
from .geo import Geo, find_known_towns
from .rules import Rules
from .sources import Context, detect
from .sources.feeds import brave_key, brave_page
from .sources.imported import PORTALS
from .sources.page import page_links, page_title
from .text import clip, fold, html_to_text

ATS_TYPES = ("greenhouse", "lever", "recruitee", "smartrecruiters", "workable")
# "Company ids" that are really part of the recruiting system's own addresses.
_NOT_AN_ID = {"embed", "www", "api", "app", "careers", "jobs", "support", "help", "j"}
# Recruiting systems the app has no feed for: every customer has its own subdomain.
SHARED_HOSTS = ("traffit.com", "erecruiter.pl", "teamtailor.com", "personio.de", "personio.com",
                "bamboohr.com", "myworkdayjobs.com", "breezy.hr", "elevato.net", "hrlink.pl", "gov.pl")
_SECOND_LEVEL = {"com", "co", "org", "net", "edu", "waw", "wroclaw", "opole", "info", "biz"}
POSITIONS = "discovery_positions"  # the setting that remembers how far each web search got
RECHECK_DAYS = 30  # a site without a careers page is looked at again after this long

_CAREER_WORDS = (r"kariera|careers?|jobs?|praca|oferty[ -]pracy|rekrutacja|dolacz[ -]do[ -](nas|zespolu)|"
                 r"join[ -](us|our[ -]team)|work[ -](with|at|for)[ -]us|pracuj[ -]z[ -]nami|praca[ -]u[ -]nas|"
                 r"vacancies|open[ -]positions|job[ -]offers")
_TEXT_EXACT = re.compile(rf"^({_CAREER_WORDS})$")
_TEXT_PART = re.compile(r"\b(kariera|careers?|oferty pracy|dolacz do (nas|zespolu|naszego)|join (us|our)|"
                        r"work (with|at|for) us|pracuj z nami|praca u nas|vacancies|open positions)\b")
_PATH = re.compile(rf"/({_CAREER_WORDS})(\.\w+)?/?$")
_HOST = re.compile(r"^(kariera|careers?|jobs?|praca)\.")
_NOT_CAREER = re.compile(r"\b(rodo|privacy|polityka|klauzula|blog|aktualnosci|news)\b")


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _on(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def site_key(url: str) -> str:
    """One key per employer's website: careers.firm.pl and www.firm.pl are the same employer."""
    host = _host(url)
    if _on(host, SHARED_HOSTS):
        return host
    labels = host.split(".")
    keep = 3 if len(labels) > 2 and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


def source_key(stype: str, params: dict) -> str:
    if stype in ATS_TYPES:
        return f"{stype}:{params.get('board') or params.get('company_id') or ''}".lower()
    return site_key(str(params.get("url") or ""))


def detect_ats(url: str) -> tuple[str, dict] | None:
    stype, params = detect(url)
    if stype in ATS_TYPES and source_key(stype, params).split(":")[1] not in _NOT_AN_ID:
        return stype, params
    return None


def source_keys(cfg: dict, db: DB) -> set[str]:
    """Employers already on the source list, turned off or not."""
    keys = {source_key(e.get("type", "page"), e) for e in cfg.get("sources") or []}
    for row in db.q("SELECT type, params FROM custom_sources"):
        keys.add(source_key(row["type"], json.loads(row["params"])))
    return keys - {""}


def pending(cfg: dict, db: DB) -> list:
    """Suggestions waiting for a decision, without employers added by hand in the meantime."""
    have = source_keys(cfg, db)
    return [s for s in db.q("SELECT * FROM suggestions WHERE status = 'new' ORDER BY created_at DESC, id DESC")
            if s["key"] not in have and s["site"] not in have]


def career_link(html: str, base_url: str) -> str | None:
    """The link on a company's page that most looks like its careers page."""
    best, best_score = None, 0
    for text, url in page_links(html, base_url):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            continue
        ats = detect_ats(url)
        host = _host(url)
        if not ats and site_key(url) != site_key(base_url) and not _on(host, SHARED_HOSTS):
            continue
        words, path = fold(text), fold(parts.path)
        if len(words) > 60 or _NOT_CAREER.search(words) or _NOT_CAREER.search(path):
            continue
        score = 0
        if _TEXT_EXACT.match(words):
            score += 4
        elif _TEXT_PART.search(words):
            score += 2
        if _PATH.search(path) or _HOST.match(host):
            score += 3
        if ats:
            score += 3
        if score > best_score:
            best, best_score = url, score
    return best


def company_name(html: str, url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", property="og:site_name")
    if meta and (meta.get("content") or "").strip():
        return clip(" ".join(meta["content"].split()), 80)
    title = " ".join(soup.title.get_text().split()) if soup.title else page_title(html)
    # "Kancelaria Nowak | Kariera": the part that isn't a generic word
    for part in re.split(r"\s+[|–—-]\s+", title):
        words = fold(part)
        if 2 < len(part) <= 60 and not _TEXT_EXACT.match(words) and words not in ("home", "strona glowna"):
            return part
    return site_key(url)


class _NoPage(Exception):
    """The site was read, and has no careers page the app could use."""


class Discovery:
    def __init__(self, cfg: dict, db: DB, fetcher: Fetcher | None = None,
                 log: Callable[[str], None] = print):
        self.cfg, self.db, self.log = cfg, db, log
        self.opts = cfg.get("discovery") or {}
        self.fetcher = fetcher or Fetcher(cfg)
        self.rules = Rules(cfg)
        self.geo = Geo(cfg)  # only for distances to known towns
        self.radius = float(cfg.get("radius_km", 100))
        self.skip = {*PORTALS, *(d.lower() for d in self.opts.get("skip_domains") or [])}
        for entry in cfg.get("sources") or []:
            if entry.get("type") == "web_search":
                self.skip.update(d.lower() for d in entry.get("skip_domains") or [])
        self.known = source_keys(cfg, db)
        cutoff = now() - timedelta(days=RECHECK_DAYS)
        for s in db.q("SELECT * FROM suggestions"):
            if s["status"] != "no_page" or from_iso(s["created_at"]) > cutoff:
                self.known.update((s["key"], s["site"]))
        self.known.discard("")

    # ---- one employer --------------------------------------------------------------

    def _open(self, url: str):
        try:
            page = self.fetcher.get(url)
        except Blocked:
            raise _NoPage("robots.txt asks bots not to read it") from None
        if page.status == 429 or page.status >= 500:
            raise RuntimeError(f"HTTP {page.status}")
        if page.status >= 400:
            raise _NoPage(f"HTTP {page.status}")
        return page

    def _resolve(self, url: str, careers_known: bool) -> tuple[str, dict, str, str]:
        """(source type, params, company name, text read) for the employer behind `url`."""
        if ats := detect_ats(url):
            return *ats, "", ""
        name = text = ""
        if not careers_known:
            home = self._open(urljoin(url, "/"))
            name, text = company_name(home.text, home.url), html_to_text(home.text)
            link = career_link(home.text, home.url)
            if not link:
                raise _NoPage("no careers page found")
            if ats := detect_ats(link):
                return *ats, name, text
            url = link
        page = self._open(url)
        if not careers_known and urlsplit(page.url).path in ("", "/") and not _HOST.match(_host(page.url)):
            raise _NoPage("its careers link leads back to the home page")
        name = name or company_name(page.text, page.url)
        text += " " + html_to_text(page.text)
        # Offers often sit on a recruiting system the careers page links to: read its feed instead.
        for _, link in page_links(page.text, page.url):
            if ats := detect_ats(link):
                return *ats, name, text
        return "page", {"url": page.url}, name, text

    def _nearby(self, text: str) -> bool:
        return any(self.geo.distance(lat, lon) <= self.radius for _, lat, lon in find_known_towns(text))

    def suggest(self, url: str, company: str = "", location: str = "", reason: str = "", found_via: str = "",
                careers_known: bool = False, need_nearby: str | None = None) -> str:
        """Look at one employer. Returns "new", "known", "skipped" or "failed".

        `need_nearby`: text already known about the employer; if given, that text or its site must
        name a town within the radius.
        """
        ats = detect_ats(url)
        site = source_key(*ats) if ats else site_key(url)
        if not site or urlsplit(url).scheme not in ("http", "https") or _on(_host(url), self.skip):
            return "skipped"
        if site in self.known:
            return "known"
        self.known.add(site)  # one look per run
        try:
            stype, params, name, text = self._resolve(url, careers_known)
            if need_nearby is not None and not self._nearby(f"{need_nearby} {text}"):
                raise _NoPage("no town nearby mentioned")
        except _NoPage as exc:
            self.log(f"  - {site}: {exc}")
            self._store(site, site, "page", {"url": url}, company, "", str(exc), found_via, "no_page")
            return "skipped"
        except (httpx.HTTPError, httpx.InvalidURL, RuntimeError, ValueError) as exc:
            self.log(f"  ! {site}: {exc}")  # maybe temporary: not stored, so it is tried again
            return "failed"
        key = source_key(stype, params)
        if key != site and key in self.known:
            # remembered, so the next runs don't open this site again
            self._store(site, site, "page", {"url": url}, company, "", f"same as {key}", found_via, "no_page")
            return "known"
        self.known.add(key)
        name = company or name or str(params.get("board") or params.get("company_id") or site)
        self._store(key, site, stype, params, name, location, reason, found_via, "new")
        self.log(f"  + {name}: {params.get('url') or key}")
        return "new"

    def _store(self, key, site, stype, params, company, location, reason, found_via, status) -> None:
        with self.db.tx():
            self.db.conn.execute(
                "INSERT INTO suggestions (key, site, type, params, company, location, reason, found_via, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "site = excluded.site, type = excluded.type, params = excluded.params, company = excluded.company, "
                "location = excluded.location, reason = excluded.reason, found_via = excluded.found_via, "
                "status = excluded.status, created_at = excluded.created_at WHERE suggestions.status = 'no_page'",
                (key, site, stype, json.dumps(params), company, location, clip(reason, 200), found_via, status,
                 iso(now())))

    # ---- where candidates come from ----------------------------------------------------

    def _from_offers(self):
        rows = self.db.q(
            "SELECT o.title, o.company, s.url FROM offer_sources s JOIN offers o ON o.id = s.offer_id "
            "WHERE s.source_kind != 'portal' AND COALESCE(o.hidden_reason, '') NOT LIKE 'AI: not%' "
            "ORDER BY o.score DESC, o.id DESC")
        for r in rows:
            yield dict(url=r["url"], company=r["company"] or "", reason=f"Had an offer: {r['title']}",
                       found_via="offers")

    def _from_search(self):
        if not brave_key():
            self.log("Web search skipped: set BRAVE_API_KEY, or run /find-legal-companies in Claude Code")
            return
        ctx = Context(cfg=self.cfg, fetcher=self.fetcher, rules=self.rules, log=self.log)
        # Where each query stands: the next result page to read, and when it last had its turn.
        # The one that has waited longest goes first, so over several runs all of them get deeper.
        queries = list(dict.fromkeys(self.opts.get("queries") or []))
        saved = self.db.get_setting(POSITIONS) or {}
        state = {q: saved.get(q) or {"page": 0, "turn": 0} for q in queries}
        turn = max((s["turn"] for s in state.values()), default=0)
        for _ in range(int(self.opts.get("max_searches", 16))):
            if not queries:
                break
            query = min(queries, key=lambda q: state[q]["turn"])
            page_no = state[query]["page"]
            self.log(f"Searching: {query}" + (f" (page {page_no + 1})" if page_no else ""))
            try:
                results, more = brave_page(ctx, query, page_no)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                self.log(f"  ! web search failed: {exc}")
                return
            for res in results:
                title = html_to_text(res.get("title", ""))
                snippet = f"{title} {html_to_text(res.get('description', ''))}"
                if self.rules.page_looks_legal(snippet):
                    yield dict(url=res.get("url", ""), reason=f"Web search: {title}", found_via="search",
                               need_nearby=snippet)
            # Not reached when the run stops in the middle of a page: the next run reads that page again.
            turn += 1
            state[query] = {"page": page_no + 1 if more else 0, "turn": turn}
            self.db.set_setting(POSITIONS, state)
            if not more:
                queries.remove(query)  # read to the end; the next run starts it over, for new results

    def run(self) -> dict:
        """Look for new employers. Stops after `max_sites` websites, so a run stays short."""
        limit = int(self.opts.get("max_sites", 40))
        totals = {"new": 0, "known": 0, "skipped": 0, "failed": 0}
        self.log("Employers behind the offers already found")
        looked = 0
        for candidates in (self._from_offers(), self._from_search()):
            for cand in candidates:
                before = len(self.known)
                totals[self.suggest(**cand)] += 1
                looked += len(self.known) > before
                if looked >= limit:
                    self.log(f"Stopped after {limit} websites; run it again to go on.")
                    break
            if looked >= limit:
                break
        self.log(f"Done: {totals['new']} new suggestion(s), waiting on the Sources page.")
        return totals

    def import_companies(self, items) -> dict:
        """Employers from JSON, e.g. found by Claude Code: company, url, and optional location, reason."""
        if isinstance(items, dict):
            items = items.get("companies")
        if not isinstance(items, list):
            raise ValueError('expected a JSON list of companies, or {"companies": [...]}')
        totals = {"new": 0, "known": 0, "skipped": 0, "failed": 0}
        for n, item in enumerate(items, 1):
            item = item if isinstance(item, dict) else {}
            get = lambda key: html_to_text(str(item.get(key) or ""))  # noqa: B023,E731
            url = str(item.get("url") or "").strip()
            if not _host(url):
                self.log(f"  ! entry {n} skipped: needs an http(s) url")
                totals["skipped"] += 1
                continue
            is_home = urlsplit(url).path in ("", "/") and not _HOST.match(_host(url))
            totals[self.suggest(url, company=get("company"), location=get("location"), reason=get("reason"),
                                found_via="Claude Code", careers_known=not is_home)] += 1
        self.log(f"Done: {totals['new']} new suggestion(s), {totals['known']} already known, "
                 f"{totals['skipped'] + totals['failed']} not usable. Approve them on the Sources page.")
        return totals


def accept(db: DB, suggestion_id: int, company: str = "", location: str = "") -> bool:
    """Turn a suggestion into a source. False if it was already decided."""
    with db.tx():
        s = db.one("SELECT * FROM suggestions WHERE id = ?", (suggestion_id,))
        changed = db.conn.execute("UPDATE suggestions SET status = 'added' WHERE id = ? AND status = 'new'",
                                  (suggestion_id,)).rowcount
        if not changed:
            return False
        params = json.loads(s["params"])
        name = company.strip() or s["company"]
        params["company"] = name
        if location.strip() and s["type"] == "page":
            params["location"] = location.strip()
        db.conn.execute("INSERT INTO custom_sources (name, type, kind, params, created_at) VALUES (?, ?, ?, ?, ?)",
                        (name, s["type"], "company", json.dumps(params), iso(now())))
    return True
