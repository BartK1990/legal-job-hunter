"""What every source gets to work with."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from ..fetch import Fetcher
from ..models import RawOffer
from ..rules import Rules


@dataclass
class Context:
    cfg: dict
    fetcher: Fetcher
    rules: Rules
    llm: object | None = None  # llm.Judge, when the AI is available
    log: Callable[[str], None] = print
    stats: dict = field(default_factory=dict)


class Source:
    """A place offers come from. Subclasses set `type` and implement `fetch`."""

    type = "base"
    default_kind = "company"

    def __init__(self, name: str, params: dict):
        self.name = name
        self.params = params
        self.kind = params.get("kind", self.default_kind)

    def fetch(self, ctx: Context) -> Iterable[RawOffer]:
        raise NotImplementedError
