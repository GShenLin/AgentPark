"""Shared state container and serialization helpers for Computer Use Complex Mode tasks."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from ..fast_actor.contracts import SteeringQueue
from ..human_guard import HumanInterruptToken

_CU_ROOT = Path(__file__).resolve().parents[1]


def compute_code_fingerprint() -> float:
    """Return latest source mtime under src/computer_use/{complex_mcp,realtime,fast_actor}."""
    latest = 0.0
    for sub in ('complex_mcp', 'realtime', 'fast_actor'):
        folder = _CU_ROOT / sub
        if not folder.is_dir():
            continue
        for py_file in folder.glob('*.py'):
            try:
                mt = py_file.stat().st_mtime
                if mt > latest:
                    latest = mt
            except OSError:
                pass
    return round(latest, 3)


_STARTED_CODE_FINGERPRINT = compute_code_fingerprint()


def is_code_stale() -> bool:
    return compute_code_fingerprint() > _STARTED_CODE_FINGERPRINT + 1e-6


class EventCancelSource:
    """Minimal cancel_source adapter backed by a threading.Event."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    def is_set(self) -> bool:
        return self._event.is_set()


@dataclass
class ComplexTask:
    task_id: str
    window: dict[str, Any]
    goal: str
    mode_hint: str
    controls: tuple[str, ...]
    record_path: str
    max_rounds: int
    revision: int = 1
    state: str = 'running'
    round: int = 0
    route: str = ''
    active_mode: str = ''
    diagnosis: str = 'Starting autonomous Complex Mode task.'
    strategy_note: str = ''
    last_error: str = ''
    latest_b64: str = ''
    latest_mime: str = 'image/jpeg'
    latest_size: tuple[int, int] = (0, 0)
    telemetry_summary: dict[str, Any] = field(default_factory=dict)
    recording_info: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    persistent_brief: str = ''
    pending_hints: list[str] = field(default_factory=list)
    applied_hints: list[str] = field(default_factory=list)
    landmark_notes: list[str] = field(default_factory=list)
    armed_combat_policy: Any = None
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)

    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    state_cond: threading.Condition = field(init=False, repr=False)
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    wake_event: threading.Event = field(default_factory=threading.Event, repr=False)
    fast_steering: SteeringQueue = field(default_factory=SteeringQueue, repr=False)
    sub_token: HumanInterruptToken | None = field(default=None, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.state_cond = threading.Condition(self.lock)

    @property
    def window_id(self) -> Any:
        return self.window.get('id')

    @property
    def window_title(self) -> str:
        return str(self.window.get('title') or '')


def snapshot_task(task: ComplexTask, *, action: str = '') -> tuple[dict[str, Any], str, str]:
    """Build thread-safe MCP status payload plus latest inline JPEG."""
    with task.lock:
        payload: dict[str, Any] = {
            'task_id': task.task_id,
            'state': task.state,
            'revision': task.revision,
            'round': task.round,
            'max_rounds': task.max_rounds,
            'elapsed_sec': round(time.monotonic() - task.created_at, 1),
            'window': task.window_title,
            'goal': task.goal,
            'route': task.route,
            'active_mode': task.active_mode,
            'diagnosis': task.diagnosis,
            'strategy_note': task.strategy_note,
            'telemetry': task.telemetry_summary,
            'history': list(task.history[-6:]),
            'landmark_notes': list(task.landmark_notes[-6:]),
            'server_pid': os.getpid(),
            'code_stale': is_code_stale(),
        }
        if action:
            payload['action'] = action
        if task.last_error:
            payload['error'] = task.last_error
        if task.recording_info is not None:
            payload['recording'] = task.recording_info
        return payload, task.latest_b64, task.latest_mime


def text_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}], 'isError': False}


def image_result(payload: dict[str, Any], b64_data: str, mime_type: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]
    if b64_data:
        content.append({'type': 'image', 'mimeType': mime_type, 'data': b64_data})
    return {'content': content, 'isError': False}
