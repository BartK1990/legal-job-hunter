"""Command line: `python -m jobhunter serve | scan | discover | import | check`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _setup(args):
    from .config import load_config
    from .db import DB
    cfg = load_config(args.config)
    db = DB(Path(cfg["_data_dir"]) / "jobs.sqlite3")
    return cfg, db


def _scanner(cfg, db, no_ai: bool):
    from .llm import Judge
    from .pipeline import Scanner
    judge = None if no_ai or not cfg["llm"].get("enabled", True) else Judge(cfg, db)
    return Scanner(cfg, db, judge=judge)


def _read_json(file: str):
    import json
    raw = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
    return json.loads(raw.decode("utf-8-sig"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobhunter", description="Legal Job Hunter")
    p.add_argument("--config", help="path to config.yaml (default: ./config.yaml, else config.example.yaml)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="start the web app")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-browser", action="store_true")
    sc = sub.add_parser("scan", help="search all sources once (for a daily scheduled task)")
    sc.add_argument("--no-ai", action="store_true", help="rules only, no AI calls")
    sc.add_argument("--only", help="run only sources whose name contains this text")
    im = sub.add_parser("import", help="add offers from a JSON file, e.g. found by Claude Code")
    im.add_argument("file", help="JSON list of offers with title and url, or - to read standard input")
    im.add_argument("--no-ai", action="store_true", help="rules only, no AI calls")
    sub.add_parser("discover", help="look for employers' career pages to suggest on the Sources page")
    ic = sub.add_parser("import-companies", help="suggest employers from a JSON file, e.g. found by Claude Code")
    ic.add_argument("file", help="JSON list of companies with company and url, or - to read standard input")
    ck = sub.add_parser("check", help="re-open stored offers and mark the closed ones")
    ck.add_argument("--limit", type=int, default=60)
    sub.add_parser("sources", help="list configured sources")
    args = p.parse_args(argv)

    cfg, db = _setup(args)
    if args.cmd == "serve":
        import threading
        import webbrowser

        import uvicorn

        from .web.app import create_app
        url = f"http://{args.host}:{args.port}/"
        if not args.no_browser:
            threading.Timer(1.5, lambda: webbrowser.open(url)).start()
        print(f"Legal Job Hunter on {url}  (Ctrl+C to stop)")
        uvicorn.run(create_app(cfg, db), host=args.host, port=args.port, log_level="warning")
    elif args.cmd == "scan":
        from .sources import build_sources
        sources = build_sources(cfg, db)
        if args.only:
            sources = [s for s in sources if args.only.lower() in s.name.lower()]
        _scanner(cfg, db, args.no_ai).scan(sources)
    elif args.cmd == "import":
        from .sources.imported import ImportedSource
        try:
            source = ImportedSource(_read_json(args.file))
        except (OSError, ValueError) as exc:
            print(f"Cannot import {args.file}: {exc}", file=sys.stderr)
            return 1
        _scanner(cfg, db, args.no_ai).scan([source])
    elif args.cmd == "discover":
        from .discover import Discovery
        Discovery(cfg, db).run()
    elif args.cmd == "import-companies":
        from .discover import Discovery
        try:
            Discovery(cfg, db).import_companies(_read_json(args.file))
        except (OSError, ValueError) as exc:
            print(f"Cannot import {args.file}: {exc}", file=sys.stderr)
            return 1
    elif args.cmd == "check":
        _scanner(cfg, db, True).check_links(args.limit)
    elif args.cmd == "sources":
        from .sources import build_sources
        for src in build_sources(cfg, db):
            print(f"{src.type:16} {src.kind:8} {src.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
