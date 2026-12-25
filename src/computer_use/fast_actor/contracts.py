"""Strict data contracts for FastDesktopActor desktop UI and live gameplay loops."""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Callable, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..realtime.contracts import Contract, LivePolicy

DEFAULT_FAST_PROVIDER = 'GPT_Official'
DEFAULT_FAST_MODEL = 'gpt-6-astra'

ActorMode = Literal['drive', 'background', 'guide']


class SteeringQueue:
    """Thread-safe queue for live user instructions injected while a task runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[str] = []
        self._revision = 0

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def push(self, instruction: str) -> int:
        text = instruction.strip()
        if not text:
            return self.revision
        with self._lock:
            self._items.append(text)
            self._revision += 1
            return self._revision

    def drain(self) -> list[str]:
        return self.drain_with_revision()[1]

    def drain_with_revision(self) -> tuple[int, list[str]]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return self._revision, items


@dataclass(frozen=True)
class FastActorConfig:
    provider_id: str = DEFAULT_FAST_PROVIDER
    model: str = DEFAULT_FAST_MODEL
    reasoning_effort: str = 'low'
    max_steps: int | None = 12
    stalled_limit: int = 3
    settle_ms: int = 200
    enable_hud: bool = True
    enable_human_guard: bool = True
    use_websocket: bool = True
    stream_steps: bool = True
    mode: ActorMode = 'drive'
    scope: Literal['desktop', 'window'] = 'desktop'
    live_review_interval_ms: int = 250


@dataclass
class FastActorDecision:
    kind: Literal['act_sequence', 'inspect_region', 'done', 'blocked', 'needs_confirmation', 'guide']
    summary: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    window_index: int | None = None
    inspect: dict[str, int] | None = None
    roi: dict[str, int] | None = None
    confirmation_reason: str = ''
    guide_text: str = ''


class LiveDecision(Contract):
    kind: Literal['act', 'done', 'blocked', 'needs_confirmation'] = Field(
        description='act=apply policy and keep playing; done=goal visually achieved; blocked/needs_confirmation=stop.'
    )
    summary: str = Field(min_length=1, max_length=240, description='Brief factual observation and action plan.')
    policy: LivePolicy | None = Field(
        default=None,
        description='Required when kind="act". Omit for done/blocked/needs_confirmation.',
    )
    goal_evidence: str = Field(
        default='',
        max_length=240,
        description='Required when kind="done". Concrete visual proof on the current frame.',
    )

    @model_validator(mode='after')
    def _validate_decision(self) -> Self:
        if self.kind == 'act' and self.policy is None:
            raise ValueError('kind="act" requires a policy.')
        if self.kind != 'act' and self.policy is not None:
            raise ValueError('Omit policy unless kind="act".')
        if self.kind == 'done' and not self.goal_evidence.strip():
            raise ValueError('kind="done" requires concrete goal_evidence.')
        return self


class GoalCheckResult(Contract):
    achieved: bool = Field(description='True ONLY if the current frame clearly proves the user goal is complete.')
    reason: str = Field(min_length=1, max_length=240, description='Concrete visual evidence from the current frame.')


@dataclass
class FastActorTurnTiming:
    turn: int
    observation_ms: int = 0
    decision_ms: int = 0
    execute_ms: int = 0
    total_ms: int = 0
    outcome: str = 'ok'


@dataclass
class FastActorResult:
    status: Literal['completed', 'interrupted_by_user', 'needs_confirmation', 'blocked', 'stalled', 'stopped', 'error']
    summary: str
    steps_executed: int = 0
    llm_turns: int = 0
    elapsed_ms: int = 0
    trace: list[str] = field(default_factory=list)
    final_observation: dict[str, Any] | None = None
    interrupt_reason: str | None = None
    confirmation_reason: str | None = None
    turn_timings: list[FastActorTurnTiming] = field(default_factory=list)
    live_stats: dict[str, Any] | None = None

    def to_tool_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'status': 'success' if self.status == 'completed' else self.status,
            'actor_status': self.status,
            'summary': self.summary,
            'steps_executed': self.steps_executed,
            'llm_turns': self.llm_turns,
            'elapsed_ms': self.elapsed_ms,
            'trace': self.trace[-12:],
            'turn_timings': [
                {
                    'turn': t.turn,
                    'observation_ms': t.observation_ms,
                    'decision_ms': t.decision_ms,
                    'execute_ms': t.execute_ms,
                    'total_ms': t.total_ms,
                    'outcome': t.outcome,
                }
                for t in self.turn_timings
            ],
        }
        if self.interrupt_reason:
            payload['interrupt_reason'] = self.interrupt_reason
        if self.confirmation_reason:
            payload['confirmation_reason'] = self.confirmation_reason
        if self.live_stats:
            payload['live'] = self.live_stats
        if self.final_observation:
            for key in ('kind', 'screenshots', 'window', 'observation_id', 'related_states'):
                if key in self.final_observation:
                    payload[key] = self.final_observation[key]
        return payload


class FastVisionClient(Protocol):
    def decide(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        mode: ActorMode = 'drive',
        cancel: Any = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> FastActorDecision: ...

    def decide_live(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        controls: tuple[str, ...],
        cancel: Any = None,
    ) -> LiveDecision: ...

    def verify_goal(
        self,
        *,
        goal: str,
        claim: str,
        image: tuple[str, str, str],
        cancel: Any = None,
    ) -> GoalCheckResult: ...

    def review_frames(
        self,
        *,
        question: str,
        images: list[tuple[str, str, str]],
        cancel: Any = None,
    ) -> Any: ...

    def close(self) -> None: ...
