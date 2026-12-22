"""SQLite storage: offers, where each offer was seen, applications (CVs sent), caches."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from .freshness import UTC, now
from .text import normalize_company, normalize_title

SCHEMA = """
CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT UNIQUE,
    title TEXT NOT NULL,
    title_key TEXT,
    company TEXT DEFAULT '',
    company_key TEXT DEFAULT '',
    location TEXT DEFAULT '',
    place TEXT,
    distance_km REAL,
    work_mode TEXT DEFAULT 'unknown',
    description TEXT DEFAULT '',
    url TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    posted_at TEXT,
    posted_source TEXT,
    valid_through TEXT,
    expired INTEGER DEFAULT 0,
    last_checked TEXT,
    rule_score INTEGER DEFAULT 0,
    level TEXT DEFAULT 'unknown',
    tags TEXT DEFAULT '[]',
    content_hash TEXT,
    llm_hash TEXT,
    llm_json TEXT,
    relevance INTEGER,
    summary TEXT,
    score REAL DEFAULT 0,
    status TEXT DEFAULT 'new',
    notes TEXT DEFAULT '',
    hidden_reason TEXT,
    own_site_only INTEGER DEFAULT 0,
    manual INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS offers_company ON offers(company_key);
CREATE TABLE IF NOT EXISTS offer_sources (
    id INTEGER PRIMARY KEY,
    offer_id INTEGER NOT NULL REFERENCES offers(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    url TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE(offer_id, url)
);
CREATE INDEX IF NOT EXISTS offer_sources_url ON offer_sources(url);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY,
    offer_id INTEGER REFERENCES offers(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    company TEXT DEFAULT '',
    url TEXT DEFAULT '',
    sent_at TEXT,
    cv_version TEXT DEFAULT '',
    channel TEXT DEFAULT '',
    contact TEXT DEFAULT '',
    status TEXT DEFAULT 'sent',
    follow_up_at TEXT,
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS custom_sources (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    kind TEXT DEFAULT 'company',
    params TEXT NOT NULL,
    enabled INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,      -- the source it would become (website or recruiting-system id)
    site TEXT NOT NULL,            -- the employer's website it was found through
    type TEXT NOT NULL,
    params TEXT NOT NULL,
    company TEXT DEFAULT '',
    location TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    found_via TEXT DEFAULT '',
    status TEXT DEFAULT 'new',     -- new | added | ignored | no_page
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    at TEXT NOT NULL,
    found INTEGER DEFAULT 0,
    kept INTEGER DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- JSON, saved in the web UI
CREATE TABLE IF NOT EXISTS geocache (key TEXT PRIMARY KEY, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS llm_cache (key TEXT PRIMARY KEY, result TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL
);
"""

APP_STATUSES = ["planned", "sent", "no answer", "interview", "task", "offer", "rejected", "withdrawn"]
OFFER_STATUSES = ["new", "saved", "applied", "hidden"]


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None


def from_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    @contextmanager
    def tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def q(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    # ---- settings saved in the web UI -------------------------------------------------

    def get_setting(self, key: str):
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else None

    def set_setting(self, key: str, value) -> None:
        """Save a setting; None removes it."""
        with self.tx():
            if value is None:
                self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                                  (key, json.dumps(value)))

    # ---- offers -------------------------------------------------------------------

    def find_duplicate(self, fingerprint: str, title: str, company: str, url: str,
                       place: str | None) -> sqlite3.Row | None:
        row = self.one("SELECT * FROM offers WHERE fingerprint = ?", (fingerprint,))
        if row:
            return row
        row = self.one("SELECT o.* FROM offers o JOIN offer_sources s ON s.offer_id = o.id "
                       "WHERE s.url = ?", (url,))
        if row:
            return row
        tkey, ckey = normalize_title(title), normalize_company(company)
        if ckey:
            cands = self.q("SELECT * FROM offers WHERE company_key = ?", (ckey,))
            threshold = 0.88
        else:
            cands = self.q("SELECT * FROM offers WHERE company_key = '' AND place IS ?", (place,))
            threshold = 0.97
        best, best_ratio = None, 0.0
        for c in cands:
            ratio = SequenceMatcher(None, tkey, c["title_key"] or "").ratio()
            if ratio > best_ratio:
                best, best_ratio = c, ratio
        return best if best_ratio >= threshold else None

    def insert_offer(self, data: dict) -> int:
        data = dict(data)
        data.setdefault("title_key", normalize_title(data.get("title")))
        data.setdefault("company_key", normalize_company(data.get("company")))
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        with self.tx():
            cur = self.conn.execute(f"INSERT INTO offers ({cols}) VALUES ({marks})", list(data.values()))
        return cur.lastrowid

    def update_offer(self, offer_id: int, **fields) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.tx():
            self.conn.execute(f"UPDATE offers SET {sets} WHERE id = ?", [*fields.values(), offer_id])

    def add_sighting(self, offer_id: int, source: str, kind: str, url: str) -> None:
        t = iso(now())
        with self.tx():
            self.conn.execute(
                "INSERT INTO offer_sources (offer_id, source, source_kind, url, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(offer_id, url) DO UPDATE SET last_seen = excluded.last_seen",
                (offer_id, source, kind, url, t, t),
            )

    def offer(self, offer_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM offers WHERE id = ?", (offer_id,))

    def sightings(self, offer_id: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM offer_sources WHERE offer_id = ? ORDER BY first_seen", (offer_id,))

    # ---- applications --------------------------------------------------------------

    def add_application(self, **fields) -> int:
        t = iso(now())
        fields.setdefault("created_at", t)
        fields.setdefault("updated_at", t)
        cols = ", ".join(fields)
        with self.tx():
            cur = self.conn.execute(f"INSERT INTO applications ({cols}) VALUES ({', '.join('?' for _ in fields)})",
                                    list(fields.values()))
            if fields.get("offer_id"):
                self.conn.execute("UPDATE offers SET status = 'applied' WHERE id = ?", (fields["offer_id"],))
        return cur.lastrowid

    def update_application(self, app_id: int, **fields) -> None:
        fields["updated_at"] = iso(now())
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.tx():
            self.conn.execute(f"UPDATE applications SET {sets} WHERE id = ?", [*fields.values(), app_id])

    # ---- caches ----------------------------------------------------------------------

    def geocache_get(self, key: str):
        row = self.one("SELECT lat, lon FROM geocache WHERE key = ?", (key,))
        return (row["lat"], row["lon"]) if row else None

    def geocache_put(self, key: str, lat, lon) -> None:
        with self.tx():
            self.conn.execute("INSERT OR REPLACE INTO geocache VALUES (?, ?, ?)", (key, lat, lon))

    def llm_cache_get(self, key: str):
        row = self.one("SELECT result FROM llm_cache WHERE key = ?", (key,))
        return json.loads(row["result"]) if row else None

    def llm_cache_put(self, key: str, result) -> None:
        with self.tx():
            self.conn.execute("INSERT OR REPLACE INTO llm_cache VALUES (?, ?, ?)",
                              (key, json.dumps(result, ensure_ascii=False), iso(now())))

    def log_usage(self, kind: str, input_tokens: int, output_tokens: int, cost: float) -> None:
        with self.tx():
            self.conn.execute("INSERT INTO llm_usage (at, kind, input_tokens, output_tokens, cost_usd) "
                              "VALUES (?, ?, ?, ?, ?)", (iso(now()), kind, input_tokens, output_tokens, cost))

    def log_run(self, source: str, found: int, kept: int, error: str | None) -> None:
        with self.tx():
            self.conn.execute("INSERT INTO source_runs (source, at, found, kept, error) VALUES (?, ?, ?, ?, ?)",
                              (source, iso(now()), found, kept, error))
