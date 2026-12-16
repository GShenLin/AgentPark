"""Incremental JSON parser emitting complete non-timed UI steps as model deltas stream."""
from __future__ import annotations

import json
from typing import Any

from ..timed_input import TIMED_ACTIONS


class IncrementalStepParser:
    """State-machine extractor for top-level `steps` items in a streaming JSON tool call.

    Emits each complete step dict only after confirming `kind == "act_sequence"`
    and verifying the step is a non-timed UI action (timed timelines must execute atomically).
    """

    def __init__(self) -> None:
        self._buf = ''
        self._pos = 0
        self._in_str = False
        self._escape = False
        self._str_start: int | None = None
        self._depth = 0
        self._in_array = False
        self._array_depth = 0
        self._expect_key = False
        self._pending_key: str | None = None
        self._expect_value_for: str | None = None
        self._in_steps = False
        self._elem_start: int | None = None
        self.kind: str | None = None
        self.disabled = False
        self._buffered: list[dict[str, Any]] = []
        self.emitted_count = 0

    def feed(self, delta: str) -> list[dict[str, Any]]:
        if self.disabled or not delta:
            return []
        self._buf += delta
        ready: list[dict[str, Any]] = []
        n = len(self._buf)
        i = self._pos
        while i < n and not self.disabled:
            ch = self._buf[i]
            if self._in_str:
                if self._escape:
                    self._escape = False
                elif ch == '\\':
                    self._escape = True
                elif ch == '"':
                    self._in_str = False
                    raw_str = self._buf[self._str_start : i + 1]
                    self._str_start = None
                    self._on_string(raw_str)
                i += 1
                continue

            if ch == '"':
                self._in_str = True
                self._str_start = i
                i += 1
                continue

            if ch in ' \t\r\n':
                i += 1
                continue

            if ch == '{':
                if self._in_steps and self._depth == 1 and self._array_depth == 1 and self._elem_start is None:
                    self._elem_start = i
                elif self._depth == 1 and self._expect_value_for == 'continuation':
                    self.disabled = True
                    self._buffered.clear()
                    break
                self._depth += 1
                if self._depth == 1:
                    self._expect_key = True
                i += 1
                continue

            if ch == '}':
                self._depth -= 1
                if self._in_steps and self._depth == 1 and self._array_depth == 1 and self._elem_start is not None:
                    raw_elem = self._buf[self._elem_start : i + 1]
                    self._elem_start = None
                    self._on_step_object(raw_elem, ready)
                elif self._depth == 1:
                    self._expect_value_for = None
                i += 1
                continue

            if ch == '[':
                if self._depth == 1 and self._expect_value_for == 'steps' and self._array_depth == 0:
                    self._in_steps = True
                self._array_depth += 1
                i += 1
                continue

            if ch == ']':
                self._array_depth = max(0, self._array_depth - 1)
                if self._in_steps and self._depth == 1 and self._array_depth == 0:
                    self._in_steps = False
                    self._expect_value_for = None
                i += 1
                continue

            if ch == ':' and self._depth == 1 and self._array_depth == 0 and self._pending_key is not None:
                self._expect_value_for = self._pending_key
                self._pending_key = None
                self._expect_key = False
                i += 1
                continue

            if ch == ',' and self._depth == 1 and self._array_depth == 0:
                self._expect_key = True
                self._pending_key = None
                self._expect_value_for = None
                i += 1
                continue

            # Primitive value token at depth 1 (e.g., null for continuation/steps)
            if self._depth == 1 and self._array_depth == 0 and self._expect_value_for is not None:
                if self._expect_value_for == 'continuation' and ch != 'n':
                    self.disabled = True
                    self._buffered.clear()
                    break
            i += 1

        self._pos = i
        if not self.disabled and self.kind == 'act_sequence' and self._buffered:
            ready.extend(self._buffered)
            self.emitted_count += len(self._buffered)
            self._buffered.clear()
        return ready

    def _on_string(self, raw_str: str) -> None:
        if self._depth != 1 or self._array_depth != 0:
            return
        try:
            value = json.loads(raw_str)
        except ValueError:
            return
        if self._expect_key:
            self._pending_key = value
            self._expect_key = False
        elif self._expect_value_for == 'kind':
            self.kind = value
            self._expect_value_for = None
            if value != 'act_sequence':
                self.disabled = True
                self._buffered.clear()
        elif self._expect_value_for is not None:
            self._expect_value_for = None

    def _on_step_object(self, raw_elem: str, ready: list[dict[str, Any]]) -> None:
        try:
            step = json.loads(raw_elem)
        except ValueError:
            self.disabled = True
            self._buffered.clear()
            return
        if not isinstance(step, dict) or step.get('action') in TIMED_ACTIONS:
            self.disabled = True
            self._buffered.clear()
            return
        if self.kind == 'act_sequence':
            ready.append(step)
            self.emitted_count += 1
        elif self.kind is None:
            self._buffered.append(step)
