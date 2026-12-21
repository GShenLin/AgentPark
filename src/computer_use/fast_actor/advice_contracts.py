"""Visual verification messages and the immutable source of each queued review."""
from __future__ import annotations

from dataclasses import dataclass
from threading import Event
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .progress import Comparison, EffectReview, Image


class Advice(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    note: str = Field(max_length=320, description='One useful check or strategy, empty if none.')


@dataclass(frozen=True)
class AdviceReceipt:
    decision: int
    source: int | None
    revision: int


@dataclass(frozen=True)
class TacticalNote:
    source: int
    started: float
    ready: float
    text: str
    cancel: Any


class AdvisorClient(Protocol):
    def advise(self, *, prompt_text: str, images: list[tuple[str, str, str]], cancel: Any) -> Advice: ...
    def verify_effect(self, *, prompt_text: str, images: list[tuple[str, str, str]], cancel: Any) -> EffectReview: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Snapshot:
    index: int
    scope: tuple
    started: float
    stop: Event
    pair: Comparison | None

    @property
    def tactical(self):
        return bool(self.pair and self.pair.live and self.pair.after.measuring)

    @property
    def needs_verification(self):
        return self.pair is not None and not self.tactical


@dataclass(frozen=True)
class ReviewRequest:
    source: Snapshot
    context: dict
    images: list[Image]
    motion: Image | None
    cancel: Any
