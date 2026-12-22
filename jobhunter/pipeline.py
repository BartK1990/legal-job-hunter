"""A scan: sources -> free rules -> distance -> dedupe -> AI (only where needed) -> score."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Callable

from . import freshness as fr
from .db import DB, from_iso, iso
from .fetch import Fetcher
from .geo import Geo, find_known_towns
from .models import RawOffer
from .rules import Rules
from .sources import Context, Source, build_sources
from .sources.jsonld import offers_from_html
from .text import fingerprint, sha

POSTED_RANK = {"source": 4, "text": 3, "ai": 3, "last-modified": 2, "first-seen": 1, None: 0}

# Points in an offer's final score. The Rules page shows these too.
AI_WEIGHT, RULE_WEIGHT, RULE_SCORE_CAP = 7, 3, 16
LEVEL_POINTS = {"junior": 10, "mid": -5, "senior": -15}
AGE_POINTS = {"fresh": 10, "recent": 5, "aging": 0, "old": -10, "unknown": 0}
OWN_SITE_POINTS, NEARBY_POINTS, NEARBY_KM, CLOSED_POINTS = 5, 5, 30, -50


class Scanner:
    def __init__(self, cfg: dict, db: DB, judge=None, fetcher: Fetcher | None = None,
                 log: Callable[[str], None] = print, geo: Geo | None = None):
        self.cfg, self.db, self.judge, self.log = cfg, db, judge, log
        self.fetcher = fetcher or Fetcher(cfg)
        self.rules = Rules(cfg)
        self.geo = geo or Geo(cfg, db.geocache_get, db.geocache_put)
        self.radius = float(cfg.get("radius_km", 100))
        self.accept_remote = bool(cfg.get("accept_remote", True))
        self.touched: set[int] = set()

    # ---- one offer ------------------------------------------------------------------

    def _locate(self, raw: RawOffer) -> tuple[str | None, float | None]:
        if "lat" in raw.extra and "lon" in raw.extra:
            place = raw.location or None
            return place, round(self.geo.distance(raw.extra["lat"], raw.extra["lon"]), 1)
        place, dist = self.geo.resolve(raw.location)
        if place is None:
            towns = find_known_towns(raw.title)  # "Prawnik - Wrocław" style titles
            if towns:
                name, lat, lon = towns[0]
                place, dist = name, round(self.geo.distance(lat, lon), 1)
        return place, dist

    def process(self, raw: RawOffer, source: Source | None = None) -> int | None:
        """Store one offer if it passes the rules. Returns its id, or None if dropped."""
        if not raw.title or not raw.url:
            return None
        rr = self.rules.judge(raw.title, raw.description, raw.location, raw.remote)
        assume_legal = bool(source and source.params.get("assume_legal"))
        if rr.excluded or (not rr.legal and not assume_legal):
            return None
        if rr.score < int(self.cfg["rules"].get("min_rule_score", 1)) and not assume_legal:
            return None
        place, dist = self._locate(raw)
        mode = rr.work_mode
        if dist is not None and dist > self.radius and not (mode == "remote" and self.accept_remote):
            return None

        t = fr.now()
        text_posted, deadline = fr.dates_from_text(raw.description, t)
        valid_through = raw.valid_through or deadline
        expired = bool((valid_through and valid_through < t) or raw.extra.get("expired_text"))
        content_hash = sha("|".join([raw.title, raw.company, raw.location, raw.description[:3000]]))
        fp = fingerprint(raw.title, raw.company)
        existing = self.db.find_duplicate(fp, raw.title, raw.company, raw.url, place)

        if existing:
            oid = existing["id"]
            first_seen = from_iso(existing["first_seen"])
            posted, psrc = fr.best_posted(raw.posted_at, text_posted, raw.last_modified, first_seen)
            updates: dict = {"last_seen": iso(t)}
            if POSTED_RANK[psrc] > POSTED_RANK.get(existing["posted_source"], 0) or (
                    psrc == existing["posted_source"] and existing["posted_at"]
                    and posted < from_iso(existing["posted_at"])):
                updates.update(posted_at=iso(posted), posted_source=psrc)
            if len(raw.description) > len(existing["description"] or ""):
                updates.update(description=raw.description, content_hash=content_hash)
            if "linkedin.com/" in (existing["url"] or "") and "linkedin.com/" not in raw.url:
                updates["url"] = raw.url  # a page the app may open, to check if the offer is still open
            if not existing["company"] and raw.company:
                updates["company"] = raw.company
            if existing["place"] is None and place is not None:
                updates.update(place=place, distance_km=dist, location=raw.location)
            if existing["work_mode"] == "unknown" and mode != "unknown":
                updates["work_mode"] = mode
            if valid_through and not existing["valid_through"]:
                updates["valid_through"] = iso(valid_through)
            if expired:
                updates["expired"] = 1
            self.db.update_offer(oid, **updates)
        else:
            posted, psrc = fr.best_posted(raw.posted_at, text_posted, raw.last_modified, t)
            oid = self.db.insert_offer({
                "fingerprint": fp, "title": raw.title, "company": raw.company, "location": raw.location,
                "place": place, "distance_km": dist, "work_mode": mode, "description": raw.description,
                "url": raw.url, "first_seen": iso(t), "last_seen": iso(t), "posted_at": iso(posted),
                "posted_source": psrc, "valid_through": iso(valid_through), "expired": int(expired),
                "rule_score": rr.score, "level": rr.level, "tags": json.dumps(rr.tags, ensure_ascii=False),
                "content_hash": content_hash,
            })
        self.db.add_sighting(oid, raw.source, raw.source_kind, raw.url)
        self.touched.add(oid)
        return oid

    # ---- AI -------------------------------------------------------------------------

    def run_ai(self, ids: set[int] | None = None) -> int:
        if self.judge is None:
            return 0
        if self.judge.disabled_reason:
            self.log(f"AI step skipped ({self.judge.disabled_reason}); offers are scored by rules only.")
            return 0
        rows = self.db.q(
            "SELECT * FROM offers WHERE expired = 0 AND status != 'hidden' "
            "AND (llm_hash IS NULL OR llm_hash != content_hash) ORDER BY rule_score DESC")
        rows = [r for r in rows if ids is None or r["id"] in ids]
        if not rows:
            return 0
        self.log(f"AI: judging {len(rows)} offer(s) with {self.judge.model} ...")
        verdicts = self.judge.judge_offers([dict(r) for r in rows])
        for r in rows:
            v = verdicts.get(r["id"])
            if v:
                self.apply_verdict(r, v)
        self.log(f"AI: {len(verdicts)} judged, {self.judge.calls} call(s), {self.judge.cost_note}")
        return len(verdicts)

    def apply_verdict(self, row, v: dict) -> None:
        up: dict = {"llm_hash": row["content_hash"], "llm_json": json.dumps(v, ensure_ascii=False),
                    "relevance": max(0, min(10, int(v.get("relevance", 0)))), "summary": v.get("summary", "")}
        exp = v.get("experience_required")
        if exp in ("none", "junior"):
            up["level"] = "junior"
        elif exp in ("mid", "senior"):
            up["level"] = exp
        if v.get("work_mode") in ("remote", "hybrid", "onsite") and row["work_mode"] in ("unknown", None):
            up["work_mode"] = v["work_mode"]
        mode = up.get("work_mode", row["work_mode"])
        if row["place"] is None and v.get("city"):
            place, dist = self.geo.resolve(v["city"])
            if place:
                up.update(place=place, distance_km=dist)
        posted = fr.parse_date(v.get("posted_date"))
        if posted and POSTED_RANK.get(row["posted_source"], 0) < POSTED_RANK["ai"] and posted <= fr.now():
            up.update(posted_at=iso(posted), posted_source="ai")
        deadline = fr.parse_date(v.get("deadline"))
        if deadline and not row["valid_through"]:
            up["valid_through"] = iso(deadline)
        if v.get("expired") or (deadline and deadline < fr.now()):
            up["expired"] = 1
        if tag := (v.get("trend_area") or "").strip():
            tags = json.loads(row["tags"] or "[]")
            if tag.lower() not in [t.lower() for t in tags]:
                up["tags"] = json.dumps(tags + [tag], ensure_ascii=False)
        reason = None
        if not v.get("is_job_offer", True):
            reason = "AI: not a job offer"
        elif not v.get("is_legal_role", True):
            reason = "AI: not a legal role"
        else:
            dist = up.get("distance_km", row["distance_km"])
            if dist is not None and dist > self.radius and not (mode == "remote" and self.accept_remote):
                reason = f"AI: workplace {dist:.0f} km away"
        if reason and row["status"] == "new":
            up.update(status="hidden", hidden_reason=reason)
        self.db.update_offer(row["id"], **up)

    # ---- scoring ----------------------------------------------------------------------

    def rescore(self) -> None:
        ref = fr.now()
        for r in self.db.q("SELECT * FROM offers"):
            kinds = {s["source_kind"] for s in self.db.sightings(r["id"])}
            own_only = int(bool(kinds) and "portal" not in kinds)
            self.db.update_offer(r["id"], score=compute_score(r, own_only, ref), own_site_only=own_only)

    # ---- full scan ----------------------------------------------------------------------

    def scan(self, sources: list[Source] | None = None) -> dict:
        sources = sources if sources is not None else build_sources(self.cfg, self.db)
        ctx = Context(cfg=self.cfg, fetcher=self.fetcher, rules=self.rules,
                      llm=self.judge if self.judge and not self.judge.disabled_reason else None, log=self.log)
        before = self.db.one("SELECT COUNT(*) AS n FROM offers")["n"]
        totals = {"sources": 0, "found": 0, "kept": 0, "errors": 0}
        for src in sources:
            self.log(f"[{src.type}] {src.name}")
            found = kept = 0
            error = None
            try:
                for raw in src.fetch(ctx):
                    found += 1
                    if self.process(raw, src) is not None:
                        kept += 1
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the scan
                error = f"{type(exc).__name__}: {exc}"
                totals["errors"] += 1
                self.log(f"  ! {error}")
            self.log(f"  found {found}, kept {kept}")
            self.db.log_run(src.name, found, kept, error)
            totals["sources"] += 1
            totals["found"] += found
            totals["kept"] += kept
        totals["ai_judged"] = self.run_ai(self.touched)
        self.rescore()
        totals["new"] = self.db.one("SELECT COUNT(*) AS n FROM offers")["n"] - before
        self.log(f"Done: {totals['new']} new offer(s), {totals['kept']} kept of {totals['found']} found.")
        return totals

    # ---- is it still open? ------------------------------------------------------------------

    def check_links(self, limit: int = 60) -> dict:
        rows = self.db.q(
            "SELECT * FROM offers WHERE expired = 0 AND status != 'hidden' AND url IS NOT NULL "
            "AND url NOT LIKE '%linkedin.com/%' "
            "ORDER BY COALESCE(last_checked, '') ASC LIMIT ?", (limit,))
        closed = 0
        for r in rows:
            gone = False
            try:
                page = self.fetcher.get(r["url"])
                if page.status in (404, 410):
                    gone = True
                elif page.status < 400:
                    text = page.text
                    if fr.looks_expired(_visible(text)):
                        gone = True
                    for job in offers_from_html(text, page.url, "", ""):
                        if job.valid_through and job.valid_through < fr.now():
                            gone = True
            except Exception as exc:  # noqa: BLE001
                self.log(f"  ? {r['url']}: {exc}")
            self.db.update_offer(r["id"], last_checked=iso(fr.now()), **({"expired": 1} if gone else {}))
            if gone:
                closed += 1
                self.log(f"  closed: {r['title']} ({r['company'] or '-'})")
        self.rescore()
        self.log(f"Checked {len(rows)} offer(s), {closed} closed.")
        return {"checked": len(rows), "closed": closed}


def _visible(html: str) -> str:
    from .text import html_to_text
    return html_to_text(html)


def compute_score(r, own_site_only: int, ref: datetime) -> float:
    """0-100ish. AI relevance when we have it, rule score otherwise, plus fit and freshness."""
    if r["relevance"] is not None:
        score = float(r["relevance"] * AI_WEIGHT)
    else:
        score = float(min(r["rule_score"] or 0, RULE_SCORE_CAP) * RULE_WEIGHT)
    score += LEVEL_POINTS.get(r["level"], 0)
    days = fr.age_days(from_iso(r["posted_at"]), ref)
    score += AGE_POINTS[fr.label(days)]
    if own_site_only:
        score += OWN_SITE_POINTS
    if r["work_mode"] == "remote" or (r["distance_km"] is not None and r["distance_km"] <= NEARBY_KM):
        score += NEARBY_POINTS
    if r["expired"]:
        score += CLOSED_POINTS
    return round(score, 1)
