"""Immutable per-trial record representation and field-cloning helpers for TrialEventJournal."""
from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field

from src.computer_use.realtime.horizon_contracts import clone_journal_value, copy_journal_entry

BAR_KEYS = frozenset({'bars_before', 'bars_after', 'bar_deltas', 'hp_before', 'hp_after', 'hp_delta'})
LIVE_STATES = frozenset({'active', 'suspended', 'resumed'})
_MISSING = object()


def trial_exec_changed(event: dict, frozen: dict) -> bool:
    non_bar = 0
    for key, val in event.items():
        if key in BAR_KEYS:
            continue
        non_bar += 1
        prev = frozen.get(key, _MISSING)
        if prev is _MISSING or prev != val:
            return True
    return non_bar != len(frozen)


def freeze_trial_exec(event: dict) -> dict:
    return {
        k: clone_journal_value(v)
        for k, v in event.items()
        if k not in BAR_KEYS
    }


def extract_bar_fields(event: dict) -> dict | None:
    bars = {}
    for key in BAR_KEYS:
        if key in event:
            bars[key] = clone_journal_value(event[key])
    return bars or None


def materialize_trial(base: dict, bars: dict | None) -> dict:
    out = copy_journal_entry(base)
    if bars:
        for key, val in bars.items():
            out[key] = clone_journal_value(val)
    return out


@dataclass(slots=True)
class TrialRecord:
    """Single trial's bounded execution-state and bar-observation version timelines."""

    token: int
    frame: int
    reason: str | None
    created_ms: int
    versions: deque[tuple[int, dict]] = field(default_factory=deque)
    bars: deque[tuple[int, dict]] = field(default_factory=deque)
    removed_ms: int | None = None
    in_pressed_index: bool = False

    def version_at(self, through_ms: int) -> dict | None:
        if self.removed_ms is not None and through_ms >= self.removed_ms:
            return None
        for recorded_ms, base in reversed(self.versions):
            if recorded_ms <= through_ms:
                return base
        return None

    def bars_at(self, through_ms: int) -> dict | None:
        for recorded_ms, bar_data in reversed(self.bars):
            if recorded_ms <= through_ms:
                return bar_data
        return None


class PressedResponseIndex:
    """Sorted frame index of pressed trial records enabling O(1) idle and bounded reverse queries."""

    def __init__(self) -> None:
        self.frames: list[int] = []
        self.records: list[TrialRecord] = []
        self.max_frame: int = -1

    def __len__(self) -> int:
        return len(self.frames)

    def clear(self) -> None:
        self.frames.clear()
        self.records.clear()
        self.max_frame = -1

    def add(self, rec: TrialRecord) -> None:
        if rec.in_pressed_index:
            return
        rec.in_pressed_index = True
        idx = bisect_right(self.frames, rec.frame)
        self.frames.insert(idx, rec.frame)
        self.records.insert(idx, rec)
        if rec.frame > self.max_frame:
            self.max_frame = rec.frame

    def prune_missing(self, live_by_token: dict[int, TrialRecord]) -> None:
        kept_frames: list[int] = []
        kept_recs: list[TrialRecord] = []
        for fr, rec in zip(self.frames, self.records):
            if live_by_token.get(rec.token) is rec:
                kept_frames.append(fr)
                kept_recs.append(rec)
            else:
                rec.in_pressed_index = False
        self.frames = kept_frames
        self.records = kept_recs
        self.max_frame = kept_frames[-1] if kept_frames else -1

    def latest_frame(self, last_frame: int, *, through_ms: int,
                     after_frame: int, reasons: frozenset[str]) -> int | None:
        if self.max_frame <= after_frame or last_frame <= after_frame:
            return None
        idx = bisect_right(self.frames, last_frame) - 1
        while idx >= 0:
            frame = self.frames[idx]
            if frame <= after_frame:
                break
            rec = self.records[idx]
            if rec.reason in reasons:
                base = rec.version_at(through_ms)
                if base is not None and base.get('presses'):
                    return frame
            idx -= 1
        return None

