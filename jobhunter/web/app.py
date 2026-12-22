"""Local web UI: browse offers, mark them, track CVs sent, manage sources, run scans."""

from __future__ import annotations

import csv
import io
import json
import threading
from collections import deque
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Annotated, Callable

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator

from .. import discover as disc
from .. import freshness as fr
from .. import pipeline, rules
from ..config import ROOT
from ..db import APP_STATUSES, OFFER_STATUSES, DB, from_iso, iso
from ..llm import EXTRACT_SYSTEM, judge_system
from ..sources import TYPES, build_sources, detect
from ..sources.feeds import brave_key
from ..sources.linkedin_mail import SETTING, LinkedInMailSource, Mailbox, env_mailbox, saved_mailbox
from ..sources.imported import site_name

HERE = Path(__file__).parent
SEARCH_SKILL = ROOT / ".claude" / "skills" / "find-legal-jobs" / "SKILL.md"

# A filter box left empty arrives as "", which means "no limit" (0).
_blank_is_zero = BeforeValidator(lambda v: 0 if v == "" else v)
BlankInt = Annotated[int, _blank_is_zero]
BlankFloat = Annotated[float, _blank_is_zero]


def search_instructions() -> str:
    """What /find-legal-jobs tells Claude Code to do, without the file's settings header."""
    try:
        text = SEARCH_SKILL.read_text(encoding="utf-8")
    except OSError:  # installed without the project folder
        return ""
    if text.startswith("---"):
        text = text.split("---", 2)[-1]
    return text.strip()


class JobRunner:
    """Runs one scan or link check at a time in a background thread and keeps its log."""

    def __init__(self):
        self.lock = threading.Lock()
        self.lines: deque[str] = deque(maxlen=500)
        self.running: str | None = None
        self.finished_at: str | None = None

    def log(self, line: str) -> None:
        self.lines.append(f"{datetime.now():%H:%M:%S} {line}")

    def start(self, name: str, fn: Callable[[Callable[[str], None]], None]) -> bool:
        if not self.lock.acquire(blocking=False):
            return False
        self.running = name
        self.lines.clear()

        def run():
            try:
                fn(self.log)
            except Exception as exc:  # noqa: BLE001
                self.log(f"FAILED: {type(exc).__name__}: {exc}")
            finally:
                self.running = None
                self.finished_at = f"{datetime.now():%Y-%m-%d %H:%M}"
                self.lock.release()

        threading.Thread(target=run, daemon=True).start()
        return True


def create_app(cfg: dict, db: DB | None = None, scanner_factory=None,
               discovery_factory=None) -> FastAPI:
    db_path = str(Path(cfg["_data_dir"]) / "jobs.sqlite3")
    db = db or DB(db_path)
    app = FastAPI(title="Legal Job Hunter")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    runner = JobRunner()
    app.state.db, app.state.runner, app.state.cfg = db, runner, cfg

    def make_scanner(log):
        if scanner_factory:
            return scanner_factory(log)
        from ..llm import Judge
        from ..pipeline import Scanner
        thread_db = DB(db.path) if db.path != ":memory:" else db
        judge = Judge(cfg, thread_db, log=log) if cfg["llm"].get("enabled", True) else None
        return Scanner(cfg, thread_db, judge=judge, log=log)

    def make_discovery(log):
        if discovery_factory:
            return discovery_factory(log)
        return disc.Discovery(cfg, DB(db.path) if db.path != ":memory:" else db, log=log)

    def age(posted: str | None) -> dict:
        days = fr.age_days(from_iso(posted))
        return {"days": days, "label": fr.label(days)}

    def short_date(s: str | None) -> str:
        d = from_iso(s)
        return d.astimezone().strftime("%Y-%m-%d") if d else ""

    templates.env.globals.update(age=age, short_date=short_date, json=json,
                                 OFFER_STATUSES=OFFER_STATUSES, APP_STATUSES=APP_STATUSES)

    def back(request: Request, default: str = "/") -> RedirectResponse:
        return RedirectResponse(request.headers.get("referer") or default, status_code=303)

    # ---- offers ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def offers(request: Request, q: str = "", status: str = "active", mode: str = "", tag: str = "",
               min_score: BlankFloat = 0, max_age: BlankInt = 0, own_only: int = 0, junior: int = 0,
               show_expired: int = 0, sort: str = "score"):
        where, params = ["1=1"], []
        if status == "active":
            where.append("status IN ('new', 'saved')")
        elif status:
            where.append("status = ?")
            params.append(status)
        if not show_expired:
            where.append("expired = 0")
        if mode == "remote":
            where.append("work_mode = 'remote'")
        elif mode == "local":
            where.append("work_mode != 'remote'")
        if q:
            where.append("(title LIKE ? OR company LIKE ? OR description LIKE ?)")
            params += [f"%{q}%"] * 3
        if tag:
            where.append("tags LIKE ?")
            params.append(f"%{tag}%")
        if min_score:
            where.append("score >= ?")
            params.append(min_score)
        if own_only:
            where.append("own_site_only = 1")
        if junior:
            where.append("level = 'junior'")
        if max_age:
            cutoff = iso(fr.now() - fr.timedelta(days=max_age))
            where.append("posted_at >= ?")
            params.append(cutoff)
        order = {"score": "score DESC", "fresh": "posted_at DESC", "new": "first_seen DESC",
                 "distance": "COALESCE(distance_km, 999) ASC"}.get(sort, "score DESC")
        rows = db.q(f"SELECT * FROM offers WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 500", params)
        # offer id -> {portal or website name: link to the offer there}, first seen first
        seen_on: dict[int, dict[str, str]] = {r["id"]: {} for r in rows}
        for s in db.q(f"SELECT offer_id, url FROM offer_sources WHERE offer_id IN ({', '.join('?' * len(rows))}) "
                      "ORDER BY first_seen, id", list(seen_on)):
            seen_on[s["offer_id"]].setdefault(site_name(s["url"]), s["url"])
        for r in rows:  # offers added by hand have only their own link
            if not seen_on[r["id"]] and site_name(r["url"]):
                seen_on[r["id"]][site_name(r["url"])] = r["url"]
        all_tags = sorted({t for r in db.q("SELECT tags FROM offers") for t in json.loads(r["tags"] or "[]")})
        counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM offers GROUP BY status")}
        return templates.TemplateResponse(request, "offers.html", {
            "rows": rows, "seen_on": seen_on, "all_tags": all_tags, "counts": counts, "runner": runner, "cfg": cfg,
            "f": {"q": q, "status": status, "mode": mode, "tag": tag, "min_score": min_score or "",
                  "max_age": max_age or "", "own_only": own_only, "junior": junior,
                  "show_expired": show_expired, "sort": sort},
        })

    @app.get("/offers/{offer_id}", response_class=HTMLResponse)
    def offer_page(request: Request, offer_id: int):
        row = db.offer(offer_id)
        if not row:
            raise HTTPException(404)
        apps = db.q("SELECT * FROM applications WHERE offer_id = ? ORDER BY created_at DESC", (offer_id,))
        verdict = json.loads(row["llm_json"]) if row["llm_json"] else None
        return templates.TemplateResponse(request, "offer.html", {
            "o": row, "sightings": db.sightings(offer_id), "apps": apps, "verdict": verdict,
            "today": datetime.now().strftime("%Y-%m-%d"),
        })

    @app.post("/offers/{offer_id}/status")
    def set_status(request: Request, offer_id: int, status: str = Form(...)):
        if status not in OFFER_STATUSES:
            raise HTTPException(400, "bad status")
        db.update_offer(offer_id, status=status, hidden_reason=None if status != "hidden" else "you")
        return back(request)

    @app.post("/offers/{offer_id}/notes")
    def set_notes(request: Request, offer_id: int, notes: str = Form("")):
        db.update_offer(offer_id, notes=notes)
        return back(request, f"/offers/{offer_id}")

    @app.post("/offers/{offer_id}/apply")
    def apply(offer_id: int, sent_at: str = Form(""), cv_version: str = Form(""), channel: str = Form(""),
              contact: str = Form(""), follow_up_at: str = Form(""), notes: str = Form("")):
        row = db.offer(offer_id)
        if not row:
            raise HTTPException(404)
        db.add_application(offer_id=offer_id, title=row["title"], company=row["company"], url=row["url"],
                           sent_at=sent_at or datetime.now().strftime("%Y-%m-%d"), cv_version=cv_version,
                           channel=channel, contact=contact, follow_up_at=follow_up_at or None,
                           notes=notes, status="sent")
        return RedirectResponse("/applications", status_code=303)

    @app.post("/offers/manual")
    def add_manual_offer(title: str = Form(...), company: str = Form(""), url: str = Form(""),
                         location: str = Form("")):
        from ..text import fingerprint
        t = iso(fr.now())
        oid = db.insert_offer({"fingerprint": fingerprint(title, company) + "-m" + t, "title": title,
                               "company": company, "url": url or None, "location": location,
                               "first_seen": t, "last_seen": t, "posted_at": t, "posted_source": "first-seen",
                               "manual": 1, "status": "saved"})
        return RedirectResponse(f"/offers/{oid}", status_code=303)

    # ---- applications ---------------------------------------------------------------

    @app.get("/applications", response_class=HTMLResponse)
    def applications(request: Request, status: str = ""):
        sql = "SELECT * FROM applications"
        params: list = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        rows = db.q(sql + " ORDER BY COALESCE(sent_at, created_at) DESC", params)
        counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM applications GROUP BY status")}
        return templates.TemplateResponse(request, "applications.html", {
            "rows": rows, "counts": counts, "status": status,
            "today": datetime.now().strftime("%Y-%m-%d"),
        })

    @app.post("/applications")
    def add_application(title: str = Form(...), company: str = Form(""), url: str = Form(""),
                        sent_at: str = Form(""), cv_version: str = Form(""), channel: str = Form(""),
                        contact: str = Form(""), follow_up_at: str = Form(""), notes: str = Form(""),
                        status: str = Form("sent")):
        db.add_application(title=title, company=company, url=url, sent_at=sent_at or None,
                           cv_version=cv_version, channel=channel, contact=contact,
                           follow_up_at=follow_up_at or None, notes=notes,
                           status=status if status in APP_STATUSES else "sent")
        return RedirectResponse("/applications", status_code=303)

    @app.post("/applications/{app_id}")
    def update_application(request: Request, app_id: int, status: str = Form(...),
                           follow_up_at: str | None = Form(None), notes: str | None = Form(None),
                           sent_at: str | None = Form(None), cv_version: str | None = Form(None)):
        if status not in APP_STATUSES:
            raise HTTPException(400, "bad status")
        fields = {"status": status}
        # only fields the form sent are changed
        for key, value in (("follow_up_at", follow_up_at), ("sent_at", sent_at)):
            if value is not None:
                fields[key] = value or None
        for key, value in (("notes", notes), ("cv_version", cv_version)):
            if value is not None:
                fields[key] = value
        db.update_application(app_id, **fields)
        return back(request, "/applications")

    @app.post("/applications/{app_id}/delete")
    def delete_application(app_id: int):
        with db.tx():
            db.conn.execute("DELETE FROM applications WHERE id = ?", (app_id,))
        return RedirectResponse("/applications", status_code=303)

    @app.get("/applications.csv")
    def applications_csv():
        rows = db.q("SELECT * FROM applications ORDER BY COALESCE(sent_at, created_at)")
        buf = io.StringIO()
        cols = ["sent_at", "status", "title", "company", "url", "cv_version", "channel", "contact",
                "follow_up_at", "notes"]
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] or "" for c in cols])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=applications.csv"})

    # ---- rules (read only) --------------------------------------------------------------

    @app.get("/rules", response_class=HTMLResponse)
    def rules_page(request: Request):
        # Everything shown comes from the settings and code a scan uses, so the page can't go out of date.
        active = rules.Rules(cfg)
        try:
            queries = [(s.name, s.params.get("queries") or []) for s in build_sources(cfg, db)
                       if s.type == "web_search"]
        except ValueError:  # the Sources page explains what is wrong
            queries = []
        return templates.TemplateResponse(request, "rules.html", {
            "cfg": cfg, "llm": cfg["llm"], "words": active.words, "fields": active.trending_words,
            "weak_fields": rules.WEAK_IN_DESCRIPTION, "points": rules, "final": pipeline,
            "judge_prompt": judge_system(cfg), "extract_prompt": EXTRACT_SYSTEM,
            "search_prompt": search_instructions(), "queries": queries,
        })

    # ---- sources ----------------------------------------------------------------------

    @app.get("/sources", response_class=HTMLResponse)
    def sources(request: Request):
        error = None
        try:
            srcs = build_sources(cfg, db)
        except ValueError as exc:
            srcs, error = [], str(exc)
        runs = {r["source"]: r for r in db.q(
            "SELECT * FROM source_runs WHERE id IN (SELECT MAX(id) FROM source_runs GROUP BY source)")}
        custom = db.q("SELECT * FROM custom_sources ORDER BY created_at DESC")
        usage = db.one("SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS tin, "
                       "COALESCE(SUM(output_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage")
        month = db.one("SELECT COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage WHERE at >= ?",
                       (iso(fr.now() - fr.timedelta(days=30)),))
        return templates.TemplateResponse(request, "sources.html", {
            "sources": srcs, "runs": runs, "suggestions": disc.pending(cfg, db),
            "ignored": db.q("SELECT * FROM suggestions WHERE status = 'ignored' ORDER BY company"), "custom": custom, "usage": usage, "month": month,
            "types": sorted(TYPES), "has_brave": bool(brave_key()),
            "mailbox": saved_mailbox(db) or env_mailbox(), "mailbox_saved": bool(saved_mailbox(db)),
            "config_path": cfg.get("_path"), "error": error, "llm": cfg["llm"],
        })

    # ---- mailbox with LinkedIn alerts (the form shows the answers without reloading the page) ----

    def mailbox_from_form(user: str, password: str, host: str) -> Mailbox:
        box = Mailbox(user, password, host)
        if not box.user:
            raise ValueError("Enter the e-mail address.")
        if not box.password:
            # The stored password only ever goes to the server and address it was stored for.
            old = saved_mailbox(db) or env_mailbox()
            if not old:
                raise ValueError("Enter the password.")
            if (old.host, old.user) != (box.host, box.user):
                raise ValueError("The address or server changed: enter the password again.")
            box.password = old.password
        return box

    @app.post("/mailbox")
    def save_mailbox(user: str = Form(""), password: str = Form(""), host: str = Form("")):
        try:
            box = mailbox_from_form(user, password, host)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        db.set_setting(SETTING, asdict(box))
        return {"ok": True, "message": "Saved. The next scan reads this mailbox."}

    @app.post("/mailbox/test")
    def test_mailbox(user: str = Form(""), password: str = Form(""), host: str = Form("")):
        try:
            box = mailbox_from_form(user, password, host)
            configured = [s for s in build_sources(cfg, db) if isinstance(s, LinkedInMailSource)]
            source = configured[0] if configured else LinkedInMailSource("LinkedIn job alerts", {})
            return {"ok": True, "message": source.test(box)}
        except Exception as exc:  # noqa: BLE001 - whatever went wrong is the test's answer
            message = str(exc) or type(exc).__name__
            return {"ok": False, "message": message[0].upper() + message[1:]}

    @app.post("/mailbox/forget")
    def forget_mailbox():
        db.set_setting(SETTING, None)
        return RedirectResponse("/sources#mailbox", status_code=303)

    @app.post("/sources")
    def add_source(url: str = Form(...), name: str = Form(""), company: str = Form(""),
                   kind: str = Form("company"), location: str = Form("")):
        stype, params = detect(url)
        if TYPES[stype].default_kind == "portal":
            kind = "portal"  # the form says "company site" unless changed
        if company:
            params["company"] = company
        if location and stype == "page":
            params["location"] = location
        with db.tx():
            db.conn.execute("INSERT INTO custom_sources (name, type, kind, params, created_at) VALUES (?, ?, ?, ?, ?)",
                            (name or company or url, stype, kind if kind in ("company", "portal") else "company",
                             json.dumps(params), iso(fr.now())))
        return RedirectResponse("/sources", status_code=303)

    @app.post("/sources/{sid}/toggle")
    def toggle_source(sid: int):
        with db.tx():
            db.conn.execute("UPDATE custom_sources SET enabled = 1 - enabled WHERE id = ?", (sid,))
        return RedirectResponse("/sources", status_code=303)

    @app.post("/sources/{sid}/delete")
    def delete_source(sid: int):
        with db.tx():
            db.conn.execute("DELETE FROM custom_sources WHERE id = ?", (sid,))
        return RedirectResponse("/sources", status_code=303)

    @app.post("/suggestions/{sid}/add")
    def add_suggestion(sid: int, company: str = Form(""), location: str = Form("")):
        disc.accept(db, sid, company, location)
        return RedirectResponse("/sources#suggested", status_code=303)

    @app.post("/suggestions/{sid}/{action}")
    def decide_suggestion(sid: int, action: str):
        change = {"ignore": ("ignored", "new"), "restore": ("new", "ignored")}.get(action)
        if not change:
            raise HTTPException(404)
        with db.tx():
            db.conn.execute("UPDATE suggestions SET status = ? WHERE id = ? AND status = ?",
                            (change[0], sid, change[1]))
        return RedirectResponse("/sources#suggested", status_code=303)

    # ---- background jobs ------------------------------------------------------------------

    @app.post("/scan")
    def scan():
        runner.start("scan", lambda log: make_scanner(log).scan())
        return RedirectResponse("/job", status_code=303)

    @app.post("/discover")
    def discover():
        runner.start("company search", lambda log: make_discovery(log).run())
        return RedirectResponse("/job", status_code=303)

    @app.post("/check")
    def check():
        runner.start("link check", lambda log: make_scanner(log).check_links())
        return RedirectResponse("/job", status_code=303)

    @app.get("/job", response_class=HTMLResponse)
    def job(request: Request):
        return templates.TemplateResponse(request, "job.html", {"runner": runner})

    @app.get("/job/log", response_class=PlainTextResponse)
    def job_log():
        return "\n".join(runner.lines)

    return app
