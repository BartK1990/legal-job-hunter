"""Load settings from config.yaml (falls back to config.example.yaml)."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict[str, Any] = {
    "home": {"name": "Oława 55-200", "lat": 50.9459, "lon": 17.2926},
    "radius_km": 100,
    "accept_remote": True,
    "data_dir": "data",
    "http": {
        "user_agent": "Mozilla/5.0 (compatible; legal-job-hunter/0.1)",
        "timeout_s": 20,
        "delay_s": 1.0,
        "respect_robots": True,
    },
    "geocoding": {"nominatim": True},
    "llm": {
        "enabled": True,
        "provider": "auto",
        "model": "claude-haiku-5-5",
        "effort": "low",
        "batch_size": 8,
        "max_calls_per_scan": 40,
        "max_description_chars": 2500,
        "price_input_per_mtok": 0.10,
        "price_output_per_mtok": 0.50,
    },
    "profile": "",
    "rules": {
        "min_rule_score": 1,
        "max_detail_pages_per_source": 40,
        "max_age_days": 60,
    },
    "keywords": {"roles": [], "trending": [], "junior": [], "senior": [], "exclude": []},
    "discovery": {
        "max_sites": 40,
        "max_searches": 16,
        "skip_domains": [
            "wikipedia.org",
            "youtube.com",
            "facebook.com",
            "instagram.com",
            "panoramafirm.pl",
            "aleo.com",
            "oferteo.pl",
            "pkt.pl",
            "rejestr.io",
        ],
        "queries": [
            "kancelaria prawna Wrocław kariera",
            "kancelaria radców prawnych Wrocław dołącz do nas",
            "kancelaria adwokacka Wrocław praca",
            "kancelaria prawna Opole kariera",
            "law firm Wrocław careers",
            "compliance AML Wrocław careers",
            "dział prawny Wrocław kariera",
            "ochrona danych osobowych RODO firma Wrocław kariera",
            "kancelaria prawna Brzeg Oława Oleśnica",
            "kancelaria radców prawnych Opole praca",
            "kancelaria prawna Legnica kariera",
            "kancelaria prawna Świdnica Wałbrzych praca",
            "kancelaria podatkowa Wrocław kariera",
            "kancelaria prawo IT własność intelektualna Wrocław",
            "shared services center Wrocław legal compliance careers",
            "contract management legal operations Wrocław careers",
        ],
    },
    "sources": [],
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def config_path() -> Path:
    env = os.environ.get("JOBHUNTER_CONFIG")
    if env:
        return Path(env)
    own = ROOT / "config.yaml"
    return own if own.exists() else ROOT / "config.example.yaml"


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else config_path()
    data: dict[str, Any] = {}
    if p.exists():
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = _merge(DEFAULTS, data)
    cfg["_path"] = str(p)
    data_dir = Path(cfg["data_dir"])
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    cfg["_data_dir"] = str(data_dir)
    return cfg
