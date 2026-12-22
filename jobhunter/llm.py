"""The cheap AI step (Claude Haiku by default), through the API or through Claude Code.

Used only where rules can't decide:
* judge_offers: reads offers that passed the free keyword filter, in batches, and says
  whether each is a real legal job, how much experience it needs, remote or not, the city,
  the publication date / deadline written in the text, and a one-line summary.
* extract_offers: lists the offers on a career page that has no structured data and
  whose links did not reveal any offers.

Every answer is cached by content, so an unchanged offer is never paid for twice, and each
scan has a hard cap on calls (llm.max_calls_per_scan).
"""

from __future__ import annotations

import json
from typing import Callable

from . import claude_code
from .text import clip, sha

JUDGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["offers"],
    "properties": {
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "is_job_offer", "is_legal_role", "relevance", "experience_required",
                             "fits_beginner", "work_mode", "city", "trend_area", "posted_date",
                             "deadline", "expired", "summary", "why"],
                "properties": {
                    "id": {"type": "integer"},
                    "is_job_offer": {"type": "boolean"},
                    "is_legal_role": {"type": "boolean"},
                    "relevance": {"type": "integer", "description": "0-10 fit for the candidate"},
                    "experience_required": {"type": "string",
                                            "enum": ["none", "junior", "mid", "senior", "unknown"]},
                    "fits_beginner": {"type": "boolean"},
                    "work_mode": {"type": "string", "enum": ["remote", "hybrid", "onsite", "unknown"]},
                    "city": {"type": "string"},
                    "trend_area": {"type": "string"},
                    "posted_date": {"type": "string"},
                    "deadline": {"type": "string"},
                    "expired": {"type": "boolean"},
                    "summary": {"type": "string"},
                    "why": {"type": "string"},
                },
            },
        }
    },
}

EXTRACT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["offers"],
    "properties": {
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "url", "location"],
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "location": {"type": "string"},
                },
            },
        }
    },
}

JUDGE_SYSTEM = """You screen job offers for one candidate in Poland. Offers are in Polish or English.

Candidate:
{profile}

For every offer you get, return one entry with the same id:
- is_job_offer: false if the text is not an open job offer (a news item, a firm's practice page, a course, a CV database).
- is_legal_role: true for work where legal knowledge is the core of the job: lawyer, trainee (aplikant), paralegal, legal assistant, legal counsel, compliance, AML/KYC, data protection (RODO/GDPR, IOD), contract management, legal operations, legal tech, AI governance, legal AI training/annotation, legal translation, court or notary office staff. False for sales, IT, accounting, HR or driving jobs that only mention a law or a contract.
- relevance: 0-10, how good this offer is for the candidate (legal field, experience they have, location or remote). 8-10: apply now. 5-7: worth a look. 0-4: poor fit.
- experience_required: none, junior (0-2 years), mid (2-5), senior (5+), unknown.
- fits_beginner: true if someone with little or no legal work experience has a real chance.
- work_mode: remote only when the job is fully remote; partly remote is hybrid.
- city: the city of the workplace as written, empty if none or fully remote.
- trend_area: a short name of the field (e.g. "privacy / GDPR", "compliance / AML", "legal tech / AI", "contracts", "litigation", "corporate", "public sector"); empty if none.
- posted_date and deadline: YYYY-MM-DD only if the text states them; otherwise empty. Do not guess.
- expired: true only if the text says the offer is closed or no longer accepting applications.
- summary: one sentence in Polish, what the job is and its key requirement.
- why: a few words on the relevance score.
"""

EXTRACT_SYSTEM = """You read the text of one web page (a company's careers page or a law firm's site) and list the open job offers on it.
List only offers in legal or legal-adjacent fields (law, compliance, AML, data protection, contracts, legal operations, legal tech, legal assistant, trainee). Ignore all other jobs.
For each give the title as written, its URL taken from the link list (use the page URL if the offer has no own link) and its location as written (empty if not stated).
Return an empty list if there are none. Never invent offers."""


def judge_system(cfg: dict) -> str:
    """The instructions the AI gets when it judges offers, with the candidate's profile filled in."""
    profile = cfg.get("profile") or "A law graduate with little or no experience."
    return JUDGE_SYSTEM.format(profile=profile.strip())


class Judge:
    def __init__(self, cfg: dict, db, client=None, log: Callable[[str], None] = print):
        llm = cfg["llm"]
        self.model = llm["model"]
        self.effort = llm.get("effort", "low")
        self.batch_size = int(llm.get("batch_size", 8))
        self.max_calls = int(llm.get("max_calls_per_scan", 40))
        self.max_desc = int(llm.get("max_description_chars", 2500))
        self.price_in = float(llm.get("price_input_per_mtok", 0.10))
        self.price_out = float(llm.get("price_output_per_mtok", 0.50))
        self.system = judge_system(cfg)
        self.db, self.log = db, log
        self.calls = 0
        self.cost = 0.0
        self.disabled_reason: str | None = None
        self.client = client
        # auto: the API if there is a key or sign-in for it, otherwise Claude Code if installed
        self.provider = "api" if client else llm.get("provider", "auto")
        if self.provider not in ("auto", "api", "claude-code"):
            raise ValueError(f"llm.provider must be auto, api or claude-code, not {self.provider!r}")
        if self.provider == "claude-code":
            if not claude_code.find_claude():
                self.disabled_reason = "AI unavailable: Claude Code is not installed"
        elif self.client is None:
            try:
                import anthropic
                self.client = anthropic.Anthropic()
            except Exception as exc:  # noqa: BLE001 - no credentials: run on rules only
                self.disabled_reason = f"AI unavailable: {exc}"

    @property
    def available(self) -> bool:
        return self.disabled_reason is None and self.calls < self.max_calls

    @property
    def cost_note(self) -> str:
        return "through Claude Code" if self.provider == "claude-code" else f"about ${self.cost:.4f}"

    def _call_claude_code(self, kind: str, system: str, user: str, schema: dict):
        try:
            data, tin, tout = claude_code.ask(system, user, schema, self.model, self.effort)
        except claude_code.ClaudeCodeError as exc:
            if exc.fatal:
                self.disabled_reason = f"Claude Code: {exc}"
            self.log(f"  ! Claude Code: {exc}")
            return None
        self.db.log_usage(kind, tin, tout, 0.0)  # covered by the Claude Code account, not the API
        return data

    def _call(self, kind: str, system: str, user: str, schema: dict, max_tokens: int, cache: bool = True):
        key = sha(json.dumps([self.model, kind, system, user]))
        if cache:
            cached = self.db.llm_cache_get(key)
            if cached is not None:
                return cached
        if not self.available:
            return None
        self.calls += 1
        if self.provider == "claude-code":
            data = self._call_claude_code(kind, system, user, schema)
            if data is not None and cache:
                self.db.llm_cache_put(key, data)
            return data
        import anthropic
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                thinking={"type": "disabled"},
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            self.disabled_reason = f"AI login failed: {exc}"
            self.log(f"  ! {self.disabled_reason}")
            return None
        except anthropic.NotFoundError as exc:
            self.disabled_reason = f"model {self.model!r} not found: {exc}"
            self.log(f"  ! {self.disabled_reason}")
            return None
        except TypeError as exc:
            # The SDK only looks for credentials when a request is sent, and raises a plain
            # TypeError if there are none: carry on with rules only.
            if "authentication" not in str(exc):
                raise
            self.calls -= 1
            if self.provider == "auto" and claude_code.find_claude():
                self.log("  no API key found: using Claude Code")
                self.provider = "claude-code"
                return self._call(kind, system, user, schema, max_tokens, cache)
            self.disabled_reason = "AI unavailable: no Anthropic sign-in or API key found"
            self.log(f"  ! {self.disabled_reason}; offers are scored by rules only")
            return None
        except anthropic.APIError as exc:
            self.log(f"  ! AI call failed: {exc}")
            return None
        usage = getattr(resp, "usage", None)
        tin = getattr(usage, "input_tokens", 0) or 0
        tout = getattr(usage, "output_tokens", 0) or 0
        cost = tin / 1e6 * self.price_in + tout / 1e6 * self.price_out
        self.cost += cost
        self.db.log_usage(kind, tin, tout, cost)
        if resp.stop_reason != "end_turn":
            self.log(f"  ! AI gave no usable answer (stop_reason={resp.stop_reason})")
            return None
        text = next((b.text for b in reversed(resp.content) if getattr(b, "type", "") == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            self.log("  ! AI answer was not valid JSON")
            return None
        if cache:
            self.db.llm_cache_put(key, data)
        return data

    def judge_offers(self, offers: list[dict]) -> dict[int, dict]:
        """offers: dicts with id, title, company, location, description. Returns id -> verdict.

        Each offer's verdict is cached on its own, so a batch only pays for offers not seen before.
        """
        system = self.system
        out: dict[int, dict] = {}
        todo = []
        for o in offers:
            body = (f"Title: {o['title']}\nCompany: {o.get('company') or '-'}\n"
                    f"Location: {o.get('location') or '-'}\n"
                    f"Description: {clip(o.get('description') or '-', self.max_desc)}")
            key = sha(json.dumps([self.model, "judge-offer", system, body]))
            cached = self.db.llm_cache_get(key)
            if cached is not None:
                out[o["id"]] = {**cached, "id": o["id"]}
            else:
                todo.append((o["id"], body, key))
        for i in range(0, len(todo), self.batch_size):
            if not self.available:
                break
            batch = todo[i:i + self.batch_size]
            user = "\n\n".join(f'<offer id="{oid}">\n{body}\n</offer>' for oid, body, _ in batch)
            data = self._call("judge", system, user, JUDGE_SCHEMA, 400 + 250 * len(batch), cache=False)
            if not data:
                continue
            keys = {oid: key for oid, _, key in batch}
            for verdict in data.get("offers", []):
                oid = verdict.get("id")
                if oid in keys:
                    out[oid] = verdict
                    self.db.llm_cache_put(keys[oid], verdict)
        return out

    def extract_offers(self, page_text: str, links: list[tuple[str, str]], page_url: str) -> list[dict]:
        link_lines = "\n".join(f"- {t[:100]} -> {u}" for t, u in links[:200])
        user = (f"Page URL: {page_url}\n\nPage text:\n{clip(page_text, 12000)}\n\nLinks on the page:\n{link_lines}")
        data = self._call("extract", EXTRACT_SYSTEM, user, EXTRACT_SCHEMA, 1500)
        if not data:
            return []
        return [o for o in data.get("offers", []) if o.get("title")]
