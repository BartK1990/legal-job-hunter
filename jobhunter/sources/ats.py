"""Company career sites run on common recruiting systems that publish open JSON feeds.

These are the "own website" offers that often never reach the job portals. Each class
takes the company's id in that system, which you can read from its careers URL
(see `detect` in sources/__init__.py).
"""

from __future__ import annotations

from typing import Iterable

from ..freshness import parse_date
from ..models import RawOffer
from ..text import html_to_text
from .base import Context, Source


def _loc(*parts) -> str:
    return ", ".join(str(p) for p in parts if p)


class Greenhouse(Source):
    type = "greenhouse"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        board = self.params["board"]
        page = ctx.fetcher.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
                               params={"content": "true"}, check_robots=False)
        page_ok(page)
        for job in page.json().get("jobs", []):
            yield RawOffer(
                title=job.get("title", ""),
                url=job.get("absolute_url", ""),
                source=self.name, source_kind=self.kind,
                company=self.params.get("company", board),
                location=(job.get("location") or {}).get("name", ""),
                description=html_to_text(job.get("content", "")),
                posted_at=parse_date(job.get("first_published")),
                last_modified=parse_date(job.get("updated_at")),
            )


class Lever(Source):
    type = "lever"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        company = self.params["company_id"]
        host = "api.eu.lever.co" if self.params.get("eu") else "api.lever.co"
        page = ctx.fetcher.get(f"https://{host}/v0/postings/{company}", params={"mode": "json"},
                               check_robots=False)
        page_ok(page)
        for job in page.json():
            cats = job.get("categories") or {}
            wt = (job.get("workplaceType") or "").lower()
            desc = " ".join(filter(None, [job.get("descriptionPlain"), job.get("additionalPlain")]))
            for lst in job.get("lists") or []:
                desc += " " + lst.get("text", "") + " " + html_to_text(lst.get("content", ""))
            yield RawOffer(
                title=job.get("text", ""),
                url=job.get("hostedUrl", ""),
                source=self.name, source_kind=self.kind,
                company=self.params.get("company", company),
                location=_loc(cats.get("location"), wt if wt and wt != "unspecified" else None),
                description=desc.strip(),
                posted_at=parse_date(job.get("createdAt")),
                remote=True if wt == "remote" else None,
            )


class Recruitee(Source):
    type = "recruitee"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        company = self.params["company_id"]
        page = ctx.fetcher.get(f"https://{company}.recruitee.com/api/offers/", check_robots=False)
        page_ok(page)
        for job in page.json().get("offers", []):
            yield RawOffer(
                title=job.get("title", ""),
                url=job.get("careers_url") or job.get("url", ""),
                source=self.name, source_kind=self.kind,
                company=job.get("company_name") or self.params.get("company", company),
                location=job.get("location") or _loc(job.get("city"), job.get("country")),
                description=html_to_text((job.get("description") or "") + " " + (job.get("requirements") or "")),
                posted_at=parse_date(job.get("published_at") or job.get("created_at")),
                remote=True if job.get("remote") and not job.get("hybrid") else None,
            )


class SmartRecruiters(Source):
    type = "smartrecruiters"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        company = self.params["company_id"]
        page = ctx.fetcher.get(f"https://api.smartrecruiters.com/v1/companies/{company}/postings",
                               params={"limit": 100}, check_robots=False)
        page_ok(page)
        for job in page.json().get("content", []):
            loc = job.get("location") or {}
            title = job.get("name", "")
            desc = ""
            # the list has no description: fetch it only for offers that look legal
            if ctx.rules.judge(title).legal and job.get("ref"):
                try:
                    detail = ctx.fetcher.get(job["ref"], check_robots=False)
                    sections = (detail.json().get("jobAd") or {}).get("sections") or {}
                    desc = " ".join(html_to_text((s or {}).get("text", "")) for s in sections.values())
                except Exception:  # noqa: BLE001 - a missing description is not fatal
                    desc = ""
            yield RawOffer(
                title=title,
                url=f"https://jobs.smartrecruiters.com/{company}/{job.get('id')}",
                source=self.name, source_kind=self.kind,
                company=(job.get("company") or {}).get("name") or self.params.get("company", company),
                location=loc.get("fullLocation") or _loc(loc.get("city"), loc.get("region"), loc.get("country")),
                description=desc,
                posted_at=parse_date(job.get("releasedDate")),
                remote=True if loc.get("remote") else None,
            )


class Workable(Source):
    type = "workable"

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        account = self.params["company_id"]
        page = ctx.fetcher.get(f"https://apply.workable.com/api/v1/widget/accounts/{account}",
                               params={"details": "true"}, check_robots=False)
        page_ok(page)
        data = page.json()
        for job in data.get("jobs", []):
            yield RawOffer(
                title=job.get("title", ""),
                url=job.get("url") or job.get("shortlink") or job.get("application_url", ""),
                source=self.name, source_kind=self.kind,
                company=data.get("name") or self.params.get("company", account),
                location=_loc(job.get("city"), job.get("state"), job.get("country")),
                description=html_to_text(job.get("description", "")),
                posted_at=parse_date(job.get("published_on") or job.get("created_at")),
                remote=True if job.get("telecommuting") else None,
            )


def page_ok(page) -> None:
    if page.status >= 400:
        raise RuntimeError(f"HTTP {page.status} from {page.url}")
