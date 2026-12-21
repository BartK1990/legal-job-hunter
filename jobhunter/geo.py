"""Distance from home (Oława by default).

Known towns in the region are resolved offline. Anything else goes to OpenStreetMap's
Nominatim (free; one request per second, results cached in the database).
"""

from __future__ import annotations

import math
import re
import time
from typing import Callable

import httpx

from .text import fold

# name, lat, lon. Multi-word names first so "Brzeg Dolny" wins over "Brzeg".
TOWNS: list[tuple[str, float, float]] = [
    ("Brzeg Dolny", 51.2730, 16.7180),
    ("Kąty Wrocławskie", 51.0310, 16.7680),
    ("Jelcz-Laskowice", 51.0400, 17.3490),
    ("Ząbkowice Śląskie", 50.5900, 16.8120),
    ("Oborniki Śląskie", 51.3000, 16.9150),
    ("Środa Śląska", 51.1640, 16.5950),
    ("Strzelce Opolskie", 50.5110, 18.3010),
    ("Kędzierzyn-Koźle", 50.3490, 18.2260),
    ("Ostrów Wielkopolski", 51.6550, 17.8070),
    ("Jelenia Góra", 50.9040, 15.7340),
    ("Wrocław", 51.1079, 17.0385),
    ("Oława", 50.9459, 17.2926),
    ("Siechnice", 51.0350, 17.1430),
    ("Czernica", 51.0480, 17.2440),
    ("Długołęka", 51.1770, 17.1950),
    ("Kobierzyce", 50.9720, 16.9310),
    ("Żórawina", 50.9810, 17.0360),
    ("Smolec", 51.0800, 16.8900),
    ("Bielany Wrocławskie", 51.0370, 16.9690),
    ("Brzeg", 50.8607, 17.4669),
    ("Opole", 50.6751, 17.9213),
    ("Strzelin", 50.7810, 17.0650),
    ("Oleśnica", 51.2097, 17.3800),
    ("Świdnica", 50.8430, 16.4880),
    ("Wałbrzych", 50.7714, 16.2843),
    ("Legnica", 51.2070, 16.1553),
    ("Dzierżoniów", 50.7280, 16.6510),
    ("Bielawa", 50.6900, 16.6230),
    ("Nysa", 50.4740, 17.3340),
    ("Namysłów", 51.0760, 17.7230),
    ("Kluczbork", 50.9720, 18.2180),
    ("Trzebnica", 51.3100, 17.0630),
    ("Milicz", 51.5260, 17.2790),
    ("Sobótka", 50.8990, 16.7440),
    ("Strzegom", 50.9610, 16.3460),
    ("Jawor", 51.0530, 16.1930),
    ("Lubin", 51.4010, 16.2010),
    ("Kłodzko", 50.4380, 16.6540),
    ("Grodków", 50.6980, 17.3850),
    ("Krapkowice", 50.4750, 17.9660),
    ("Prudnik", 50.3220, 17.5770),
    ("Kępno", 51.2790, 17.9890),
    ("Krotoszyn", 51.6970, 17.4370),
    ("Rawicz", 51.6090, 16.8580),
    ("Głogów", 51.6640, 16.0840),
    ("Bolesławiec", 51.2630, 15.5700),
    ("Poznań", 52.4064, 16.9252),
    ("Katowice", 50.2649, 19.0238),
    ("Kraków", 50.0647, 19.9450),
    ("Łódź", 51.7592, 19.4560),
    ("Warszawa", 52.2297, 21.0122),
    ("Gdańsk", 54.3520, 18.6466),
]


def _town_pattern(name: str) -> re.Pattern:
    words = fold(name).replace("-", " ").split()
    # stem each word (drop last letter) and allow up to 3 letters of Polish endings:
    # Wrocław -> Wrocławiu, Oława -> Oławie, Opole -> Opolu, but not adjectives: "opolskie",
    # or street names such as "Oławska 17".
    stems = [re.escape(w[:-1] if len(w) > 3 else w) + r"(?!sk)[a-z]{0,3}" for w in words]
    return re.compile(r"(?<![a-z])" + r"[\s-]+".join(stems) + r"(?![a-z])")


_PATTERNS = [(name, lat, lon, _town_pattern(name)) for name, lat, lon in TOWNS]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def find_known_towns(location: str) -> list[tuple[str, float, float]]:
    text = fold(location).replace("-", " ")
    found = []
    for name, lat, lon, pat in _PATTERNS:
        if pat.search(text):
            found.append((name, lat, lon))
            text = pat.sub(" ", text)
    return found


class Geo:
    """Resolve a location text to the nearest place and its distance from home."""

    def __init__(self, cfg: dict, cache_get: Callable[[str], tuple | None] | None = None,
                 cache_put: Callable[[str, float | None, float | None], None] | None = None,
                 client: httpx.Client | None = None):
        self.home_lat = float(cfg["home"]["lat"])
        self.home_lon = float(cfg["home"]["lon"])
        self.use_nominatim = bool(cfg.get("geocoding", {}).get("nominatim", True))
        self.user_agent = cfg.get("http", {}).get("user_agent", "legal-job-hunter/0.1")
        self.cache_get, self.cache_put = cache_get, cache_put
        self.client = client
        self._last_call = 0.0

    def distance(self, lat: float, lon: float) -> float:
        return haversine_km(self.home_lat, self.home_lon, lat, lon)

    def resolve(self, location: str) -> tuple[str | None, float | None]:
        """Return (place name, km from home) for the nearest place named in `location`."""
        if not location or not location.strip():
            return None, None
        towns = find_known_towns(location)
        if towns:
            best = min(towns, key=lambda t: self.distance(t[1], t[2]))
            return best[0], round(self.distance(best[1], best[2]), 1)
        coords = self._nominatim(location)
        if coords:
            return location.strip(), round(self.distance(*coords), 1)
        return None, None

    def _nominatim(self, location: str) -> tuple[float, float] | None:
        key = fold(location)[:200]
        if not key or len(key) < 3:
            return None
        if self.cache_get:
            hit = self.cache_get(key)
            if hit is not None:
                return (hit[0], hit[1]) if hit[0] is not None else None
        if not self.use_nominatim:
            return None
        wait = 1.1 - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()
        coords = None
        try:
            client = self.client or httpx.Client(timeout=15)
            r = client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": location, "format": "json", "limit": 1, "countrycodes": "pl"},
                headers={"User-Agent": self.user_agent, "Accept-Language": "pl"},
            )
            if r.status_code == 200 and r.json():
                coords = (float(r.json()[0]["lat"]), float(r.json()[0]["lon"]))
        except (httpx.HTTPError, ValueError, KeyError):
            return None  # network trouble: don't cache, try again next time
        if self.cache_put:
            self.cache_put(key, *(coords or (None, None)))
        return coords
