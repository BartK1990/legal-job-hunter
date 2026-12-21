import json
from datetime import timedelta

import pytest

from jobhunter.config import load_config
from jobhunter.db import DB
from jobhunter.fetch import Page
from jobhunter.freshness import now


class FakeFetcher:
    """Serves canned pages by URL instead of the internet."""

    def __init__(self, pages: dict):
        self.pages = pages
        self.calls = []

    def get(self, url, params=None, headers=None, check_robots=True):
        self.calls.append(url)
        if url not in self.pages:
            return Page(url=url, status=404, text="not found", content_type="text/html")
        body = self.pages[url]
        if not isinstance(body, str):
            body = json.dumps(body)
        return Page(url=url, status=200, text=body, content_type="text/html")


class FakeBlock:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class FakeUsage:
    input_tokens = 1000
    output_tokens = 200


class FakeResponse:
    def __init__(self, data, stop_reason="end_turn"):
        self.content = [FakeBlock(json.dumps(data))]
        self.stop_reason = stop_reason
        self.usage = FakeUsage()


class FakeClaude:
    """Stands in for anthropic.Anthropic(); `answer(kwargs)` builds each reply."""

    def __init__(self, answer):
        self.requests = []
        self.messages = self
        self._answer = answer

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return FakeResponse(self._answer(kwargs))


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c["sources"] = []
    c["geocoding"]["nominatim"] = False
    c["http"]["delay_s"] = 0
    c["_data_dir"] = str(tmp_path)
    return c


@pytest.fixture
def db():
    return DB(":memory:")


def days_ago(n):
    return (now() - timedelta(days=n)).strftime("%Y-%m-%d")


def jsonld_page(*jobs):
    scripts = "".join(f'<script type="application/ld+json">{json.dumps(j)}</script>' for j in jobs)
    return f"<html><head>{scripts}</head><body><h1>Oferta</h1></body></html>"


def job(title, city="Wrocław", company="Kancelaria Nowak sp.k.", posted=None, valid=None, remote=False,
        description="Szukamy osoby do zespołu prawnego."):
    data = {
        "@context": "https://schema.org", "@type": "JobPosting", "title": title,
        "hiringOrganization": {"@type": "Organization", "name": company},
        "jobLocation": {"@type": "Place", "address": {"addressLocality": city}},
        "description": f"<p>{description}</p>",
        "datePosted": posted or days_ago(2),
    }
    if valid:
        data["validThrough"] = valid
    if remote:
        data["jobLocationType"] = "TELECOMMUTE"
    return data
