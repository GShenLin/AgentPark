"""Strict data contracts for the FastDesktopActor visual execution loop."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import threading
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..realtime.navigation import Continuation, MotionDecision
from ..realtime.policy import Box, Policy


from .telemetry import summarize_timings

if TYPE_CHECKING:
    from .gameplay import GameplayChoices
    from .live import Decision


DEFAULT_FAST_PROVIDER = 'GPT_GSL'
DEFAULT_FAST_MODEL = 'gpt-6.1-terra'
ActorMode = Literal['drive', 'background', 'guide']
ActorScope = Literal['desktop', 'window']


@dataclass(frozen=True)
class FastActorConfig:
    provider_id: str = DEFAULT_FAST_PROVIDER
    model: str = DEFAULT_FAST_MODEL
    reasoning_effort: str = 'low'
    max_steps: int | None = 12
    image_profile: str = 'fast'
    settle_mode: str = 'smart'
    settle_ms: int = 150
    stalled_limit: int = 3
    enable_hud: bool = True
    enable_human_guard: bool = True
    mode: ActorMode = 'drive'
    scope: ActorScope = 'desktop'
    use_websocket: bool = True
    stream_steps: bool = True
    review_grace_sec: int = 120


class RoiRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(default=240, ge=16, le=640)
    height: int = Field(default=240, ge=16, le=640)
    grid_step: int = Field(default=20, ge=10, le=100)
    coordinate_space: Literal['image_pixels', 'window_pixels'] = 'image_pixels'


class ReflexPlan(Policy):
    """Short foreground policy. A fresh actor observation follows completion or expiry."""
    anchor: Box
    max_actions: int = Field(default=1, ge=1)
    timeout_ms: int | None = Field(default=None, ge=100)

    @model_validator(mode='after')
    def active(self):
        if self.tuning.paused:
            raise ValueError('A fast actor reflex must be executable. Use a standalone session for calibration.')
        return self


class FastActorDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal[
        'act_sequence',
        'reflex',
        'inspect_region',
        'select_window',
        'launch_app',
        'done',
        'blocked',
        'needs_confirmation',
    ]
    summary: str = Field(min_length=1, max_length=240)
    steps: list[dict[str, Any]] | None = None
    continuation: Continuation | None = None
    reflex: ReflexPlan | None = None
    roi: RoiRequest | None = None
    window_id: int | None = None
    app: str | None = None
    confirmation_reason: str | None = None

    @model_validator(mode='after')
    def validate_plan(self):
        if (self.kind == 'reflex') != (self.reflex is not None):
            raise ValueError('Only a reflex decision requires a reflex policy.')
        if self.kind != 'act_sequence' and (self.continuation is not None or self.steps is not None):
            raise ValueError('Only act_sequence accepts steps and continuation.')
        return self


class SteeringQueue:
    """Thread-safe queue for live mid-task steering (e.g. from Realtime Voice barge-in)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[str] = deque(maxlen=16)
        self._revision = 0

    def push(self, instruction: str) -> None:
        cleaned = str(instruction or '').strip()
        if not cleaned:
            return
        with self._lock:
            self._items.append(cleaned)
            self._revision += 1

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def drain(self) -> list[str]:
        return self.drain_with_revision()[1]

    def drain_with_revision(self) -> tuple[int, list[str]]:
        """Atomically associate drained instructions with their revision."""
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return self._revision, items


FastActorStatus = Literal[
    'completed', 'stalled', 'blocked', 'needs_confirmation',
    'interrupted_by_user', 'stopped', 'max_steps', 'error',
]


@dataclass
class FastActorTurnTiming:
    """Wall-clock times per model attempt, in milliseconds.

    Execution includes any observation returned by the action service;
    observation_ms measures separate preparation/refresh before inference.
    """

    turn: int
    decision_ms: int = 0
    execute_ms: int = 0
    observation_ms: int = 0
    elapsed_ms: int = 0
    decision_kind: str | None = None
    reflex: dict[str, Any] | None = None
    clocks: dict[str, Any] | None = None
    outcome: Literal['accepted', 'invalidated', 'cancelled', 'rejected', 'transport_error', 'blocked'] = 'cancelled'


@dataclass
class FastActorResult:
    status: FastActorStatus
    summary: str
    steps_executed: int
    llm_turns: int
    elapsed_ms: int
    interrupt_reason: str | None = None
    confirmation_reason: str | None = None
    trace: list[str] = field(default_factory=list)
    final_observation: dict[str, Any] | None = None
    turn_timings: list[FastActorTurnTiming] = field(default_factory=list)

    def to_tool_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'status': 'success' if self.status == 'completed' else self.status,
            'actor_status': self.status,
            'summary': self.summary,
            'steps_executed': self.steps_executed,
            'llm_turns': self.llm_turns,
            'elapsed_ms': self.elapsed_ms,
        }
        # Keep the control mode and interruption diagnostics visible in short
        # runtime previews even when a long trace or screenshots follow.
        if self.turn_timings:
            last = self.turn_timings[-1]
            if last.decision_kind == 'live_game' and last.reflex:
                payload['live'] = {key: last.reflex[key] for key in (
                    'mode', 'reason', 'interrupts', 'last_interrupt', 'discarded_reviews',
                    'max_pause_ms', 'tracking_losses', 'reacquired', 'evaluated_fps') if key in last.reflex}
        payload['trace'] = self.trace
        payload['turn_timings'] = [asdict(timing) for timing in self.turn_timings]
        if self.turn_timings:
            payload['latency_summary'] = summarize_timings(self.turn_timings)
        if self.interrupt_reason:
            payload['interrupt_reason'] = self.interrupt_reason
        if self.confirmation_reason:
            payload['confirmation_reason'] = self.confirmation_reason
        if self.final_observation is not None:
            # Preserve computer_use_state shape so tool_result_processing forwards the final verified image.
            if self.final_observation.get('screenshots'):
                payload['kind'] = 'computer_use_state'
                payload['screenshots'] = self.final_observation['screenshots'][:1]
            for key in ('input_window', 'input_events', 'controls', 'input_events_truncated'):
                if key in self.final_observation:
                    payload[key] = self.final_observation[key]
            payload['window'] = self.final_observation.get('window')
            payload['observation_id'] = self.final_observation.get('observation_id')
        return payload


class FastVisionClient(Protocol):
    def decide_live(self, *, prompt_text: str, images: list[tuple[str, str, str]],
                    controls: list[str], cancel: Any, records: int = 0, saved_cues: bool = False,
                    learning: bool = False, trials: tuple[int, ...] = (), lesson: int = 0,
                    directions=None, advice: bool = False, meter: bool = False) -> Decision: ...

    def decide_gameplay(self, *, prompt_text: str, images: list[tuple[str, str, str]],
                        scope: GameplayChoices, cancel: Any) -> FastActorDecision: ...

    def decide(
        self,
        *,
        prompt_text: str,
        images: list[tuple[str, str, str]],
        cancel: Any = None,
        mode: ActorMode = 'drive',
        on_step: Callable[[dict[str, Any]], None] | None = None,
    ) -> FastActorDecision:
        """Return the next structured decision from (label, mime_type, base64) images."""

    def plan_motion(self, *, prompt_text: str, images: list[tuple[str, str, str]],
                    controls: list[str], cancel: Any) -> MotionDecision: ...
