"""Strict data contracts for the FastDesktopActor visual execution loop."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


DEFAULT_FAST_PROVIDER = 'GPT_GSL'
DEFAULT_FAST_MODEL = 'gpt-6.1-terra'


@dataclass(frozen=True)
class FastActorConfig:
    provider_id: str = DEFAULT_FAST_PROVIDER
    model: str = DEFAULT_FAST_MODEL
    reasoning_effort: str = 'low'
    max_steps: int = 12
    timeout_sec: int = 90
    image_profile: str = 'fast'
    settle_mode: str = 'smart'
    settle_ms: int = 300
    stalled_limit: int = 3
    enable_hud: bool = True
    enable_human_guard: bool = True


class RoiRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(default=240, ge=16, le=640)
    height: int = Field(default=240, ge=16, le=640)
    grid_step: int = Field(default=20, ge=10, le=100)
    coordinate_space: Literal['image_pixels', 'window_pixels'] = 'image_pixels'


class FastActorDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal[
        'act_sequence',
        'inspect_region',
        'select_window',
        'launch_app',
        'done',
        'blocked',
        'needs_confirmation',
    ]
    summary: str = Field(min_length=1, max_length=240)
    steps: list[dict[str, Any]] | None = None
    roi: RoiRequest | None = None
    window_id: int | None = None
    app: str | None = None
    confirmation_reason: str | None = None


class SteeringQueue:
    """Thread-safe queue for live mid-task steering (e.g. from Realtime Voice barge-in)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[str] = deque(maxlen=16)

    def push(self, instruction: str) -> None:
        cleaned = str(instruction or '').strip()
        if not cleaned:
            return
        with self._lock:
            self._items.append(cleaned)

    def drain(self) -> list[str]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items


@dataclass
class FastActorResult:
    status: Literal[
        'completed',
        'stalled',
        'blocked',
        'needs_confirmation',
        'interrupted_by_user',
        'stopped',
        'max_steps',
        'error',
    ]
    summary: str
    steps_executed: int
    llm_turns: int
    elapsed_ms: int
    interrupt_reason: str | None = None
    confirmation_reason: str | None = None
    trace: list[str] = field(default_factory=list)
    final_observation: dict[str, Any] | None = None

    def to_tool_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'status': 'success' if self.status == 'completed' else self.status,
            'actor_status': self.status,
            'summary': self.summary,
            'steps_executed': self.steps_executed,
            'llm_turns': self.llm_turns,
            'elapsed_ms': self.elapsed_ms,
            'trace': self.trace,
        }
        if self.interrupt_reason:
            payload['interrupt_reason'] = self.interrupt_reason
        if self.confirmation_reason:
            payload['confirmation_reason'] = self.confirmation_reason
        if self.final_observation is not None:
            # Preserve computer_use_state shape so tool_result_processing forwards the final verified image.
            if self.final_observation.get('screenshots'):
                payload['kind'] = 'computer_use_state'
                payload['screenshots'] = self.final_observation['screenshots'][:1]
            payload['window'] = self.final_observation.get('window')
            payload['observation_id'] = self.final_observation.get('observation_id')
        return payload
