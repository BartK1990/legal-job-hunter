"""Polite HTTP: one shared client, a pause between requests to the same site, robots.txt."""

from __future__ import annotations

import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx


class Blocked(Exception):
    """robots.txt disallows this URL."""


@dataclass
class Page:
    url: str
    status: int
    text: str
    content_type: str
    last_modified: object = None  # datetime | None

    def json(self):
        import json
        return json.loads(self.text)


class Fetcher:
    def __init__(self, cfg: dict, client: httpx.Client | None = None):
        http = cfg.get("http", {})
        self.user_agent = http.get("user_agent", "legal-job-hunter/0.1")
        self.delay = float(http.get("delay_s", 1.0))
        self.respect_robots = bool(http.get("respect_robots", True))
        self.client = client or httpx.Client(
            timeout=float(http.get("timeout_s", 20)),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent, "Accept-Language": "pl,en;q=0.8"},
        )
        self._last: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}

    def _allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            rp = None
            try:
                r = self.client.get(base + "/robots.txt")
                if r.status_code == 200:
                    rp = RobotFileParser()
                    rp.parse(r.text.splitlines())
            except httpx.HTTPError:
                rp = None
            self._robots[base] = rp
        rp = self._robots[base]
        return rp is None or rp.can_fetch(self.user_agent, url)

    def _wait(self, host: str) -> None:
        wait = self.delay - (time.monotonic() - self._last.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str, params: dict | None = None, headers: dict | None = None,
            check_robots: bool = True) -> Page:
        host = (urlsplit(url).hostname or "").lower()
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            raise Blocked("LinkedIn does not allow automated reading")  # whatever respect_robots says
        if check_robots and not self._allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        self._wait(urlsplit(url).netloc)
        r = self.client.get(url, params=params, headers=headers)
        lm = None
        if r.headers.get("last-modified"):
            try:
                lm = parsedate_to_datetime(r.headers["last-modified"])
            except (TypeError, ValueError):
                lm = None
        return Page(url=str(r.url), status=r.status_code, text=r.text,
                    content_type=r.headers.get("content-type", ""), last_modified=lm)
