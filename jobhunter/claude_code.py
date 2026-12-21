"""Run the AI step through Claude Code (`claude -p`) instead of the API.

Claude Code uses whatever account it is signed in to, so a Claude subscription is enough and
no API key is needed. It runs with no tools, no plugins and no project files: it only turns
the offer texts it is given into JSON.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

# An API key in the environment would make Claude Code bill the API instead of the subscription.
_API_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ClaudeCodeError(Exception):
    def __init__(self, message: str, fatal: bool = True):
        super().__init__(message)
        self.fatal = fatal  # True: later calls in this scan would fail too (not signed in, limit reached)


def find_claude() -> str | None:
    return shutil.which("claude")


def ask(system: str, user: str, schema: dict, model: str, effort: str = "low",
        timeout_s: float = 180) -> tuple[dict, int, int]:
    """Returns (answer matching the schema, input tokens, output tokens)."""
    exe = find_claude()
    if not exe:
        raise ClaudeCodeError("Claude Code is not installed (no `claude` command found)")
    cmd = [exe, "-p", "--model", model, "--effort", effort, "--output-format", "json",
           "--json-schema", json.dumps(schema), "--system-prompt", system, "--tools", "",
           "--safe-mode", "--strict-mcp-config", "--no-session-persistence"]
    env = {k: v for k, v in os.environ.items() if k not in _API_VARS}
    try:
        with tempfile.TemporaryDirectory() as empty_dir:
            p = subprocess.run(cmd, input=user, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, cwd=empty_dir, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise ClaudeCodeError(f"no answer from Claude Code in {timeout_s:.0f} s", fatal=False) from None
    except OSError as exc:
        raise ClaudeCodeError(f"could not start Claude Code: {exc}") from exc
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise ClaudeCodeError((p.stderr or p.stdout or f"exit code {p.returncode}").strip()[:300]) from None
    if out.get("is_error"):
        # e.g. "Please run /login" or a usage limit; a failed answer format is only this batch's problem
        fatal = not str(out.get("subtype", "")).startswith("error_max")
        raise ClaudeCodeError(str(out.get("result") or out.get("subtype"))[:300], fatal=fatal)
    data = out.get("structured_output")
    if not isinstance(data, dict):
        raise ClaudeCodeError("the answer had no structured data", fatal=False)
    u = out.get("usage") or {}
    tin = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return data, tin, u.get("output_tokens") or 0
