"""Cooperative run/turn cancellation and wall-clock measurement."""
from __future__ import annotations

from contextlib import contextmanager
from time import perf_counter
from typing import Any, Iterator, Literal, Protocol

from src.runtime_cancellation import (
    CancellationRequested,
    is_cancel_requested,
    raise_if_cancel_requested,
)
from ..human_guard import HumanInterruptToken
from .contracts import FastActorTurnTiming


class RunCancellation:
    def __init__(self, source: Any, token: HumanInterruptToken, deadline: float) -> None:
        self.source = source
        self.token = token
        self.deadline = deadline

    def is_set(self) -> bool:
        return self.token.is_triggered or is_cancel_requested(self.source) or perf_counter() >= self.deadline

    def check(self) -> None:
        self.token.raise_if_triggered()
        raise_if_cancel_requested(self.source)
        if perf_counter() >= self.deadline:
            raise CancellationRequested('Desktop task reached time budget before completion.')


class CancellationSource(Protocol):
    def is_set(self) -> bool: ...


class RevisionSource(Protocol):
    @property
    def revision(self) -> int: ...


class TurnCancellation:
    """One control decision or read-only review, invalidated independently of the session."""

    def __init__(self, run: CancellationSource, steering: RevisionSource, revision: int) -> None:
        self.run = run
        self.steering = steering
        self.revision = revision

    @property
    def invalidated(self) -> bool:
        return self.steering.revision != self.revision

    def is_set(self) -> bool:
        return self.run.is_set() or self.invalidated

    def check(self) -> None:
        raise_if_cancel_requested(self.run)
        if self.invalidated:
            raise CancellationRequested('Desktop turn superseded by live steering.')


def elapsed_ms(started: float) -> int:
    return round((perf_counter() - started) * 1000)


@contextmanager
def measure(
    timing: FastActorTurnTiming,
    phase: Literal['decision_ms', 'execute_ms', 'observation_ms'],
) -> Iterator[None]:
    started = perf_counter()
    try:
        yield
    finally:
        setattr(timing, phase, elapsed_ms(started))
