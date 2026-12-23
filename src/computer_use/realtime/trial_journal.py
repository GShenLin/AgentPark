"""Incremental per-entry two-axis journal for short-horizon trials (execution ms + bar obs ms)."""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from threading import Lock

from .trial_journal_records import (
    LIVE_STATES,
    PressedResponseIndex,
    TrialRecord,
    extract_bar_fields,
    freeze_trial_exec,
    materialize_trial,
    trial_exec_changed,
)

DEFAULT_MAX_VERSIONS_PER_TRIAL = 8
DEFAULT_MAX_RETAINED_TRIALS = 2048
_MAX_OBS_PER_TRIAL = 8


def _validate_positive_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f'{name} must be a positive int, got {value!r}.')


class TrialEventJournal:
    """Retain per-trial incremental versions trimmed by retained frame window with O(1) idle queries."""

    def __init__(
        self,
        *,
        max_snapshots: int | None = None,
        max_versions_per_entry: int = DEFAULT_MAX_VERSIONS_PER_TRIAL,
        max_entries: int = DEFAULT_MAX_RETAINED_TRIALS,
    ):
        if max_snapshots is not None:
            _validate_positive_int('max_snapshots', max_snapshots)
        _validate_positive_int('max_versions_per_entry', max_versions_per_entry)
        _validate_positive_int('max_entries', max_entries)
        self.max_snapshots = max_snapshots
        self.max_versions_per_entry = max_versions_per_entry
        self.max_entries = max_entries
        self._lock = Lock()
        self._next_token = 1
        self._live_tokens: dict[int, tuple[dict, int]] = {}
        self._records: deque[TrialRecord] = deque()
        self._by_token: dict[int, TrialRecord] = {}
        self._pressed = PressedResponseIndex()
        self._commit_times: deque[int] | None = deque(maxlen=max_snapshots) if max_snapshots is not None else None
        self._last_exec_ms: int | None = None
        self._evicted_before_ms: int | None = None
        self._min_frame: int | None = None
        self._frame_sorted = True
        self._last_hist_len = 0
        self._last_hist_tail: dict | None = None
        self._last_guard_len = 0
        self._last_guard_tail: dict | None = None
        self._watched: list[tuple[dict, int]] = []
        self._evicted = False

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def clear(self) -> None:
        with self._lock:
            self._live_tokens.clear()
            self._records.clear()
            self._by_token.clear()
            self._pressed.clear()
            if self._commit_times is not None:
                self._commit_times.clear()
            self._last_exec_ms = None
            self._evicted_before_ms = None
            self._min_frame = None
            self._frame_sorted = True
            self._last_hist_len = 0
            self._last_hist_tail = None
            self._last_guard_len = 0
            self._last_guard_tail = None
            self._watched.clear()
            self._evicted = False

    def _token_for_locked(self, event: dict, *, create: bool = True) -> int | None:
        ev_id = id(event)
        existing = self._live_tokens.get(ev_id)
        if existing is not None and existing[0] is event:
            return existing[1]
        if not create:
            return None
        token = self._next_token
        self._next_token += 1
        self._live_tokens[ev_id] = (event, token)
        return token

    def _drop_record_locked(self, rec: TrialRecord) -> bool:
        self._by_token.pop(rec.token, None)
        return rec.in_pressed_index

    @staticmethod
    def _record_bar_entry_locked(rec: TrialRecord, obs_ms: int, bars: dict) -> bool:
        hist = rec.bars
        if hist and (hist[-1][1] == bars or obs_ms < hist[-1][0]):
            return False
        if hist and hist[-1][0] == obs_ms:
            hist[-1] = (obs_ms, bars)
        else:
            hist.append((obs_ms, bars))
        return True

    def record_bars(self, obs_ms: int, history: Sequence[dict]) -> bool:
        """Record pre/post-contact HUD bar observations under the sample observation timestamp."""
        if obs_ms < 0 or not history:
            return False
        updated = False
        with self._lock:
            for idx in range(len(history) - 1, -1, -1):
                event = history[idx]
                if event.get('reason') != 'timed_guard':
                    continue
                pred = event.get('predicted_ms')
                if pred is not None and obs_ms - pred > 500:
                    break
                bars = extract_bar_fields(event)
                if not bars:
                    continue
                tok = self._token_for_locked(event, create=False)
                rec = self._by_token.get(tok) if tok is not None else None
                if rec is not None and self._record_bar_entry_locked(rec, obs_ms, bars):
                    updated = True
        return updated

    def _advance_commit_clock_locked(self, exec_ms: int) -> None:
        self._last_exec_ms = exec_ms
        times = self._commit_times
        if times is None or (times and times[-1] == exec_ms):
            return
        if len(times) == times.maxlen:
            times.append(exec_ms)
            self._evicted = True
            self._evicted_before_ms = times[0]
            self._prune_removed_before_locked(self._evicted_before_ms)
        else:
            times.append(exec_ms)

    def _prune_removed_before_locked(self, floor_ms: int) -> None:
        kept: deque[TrialRecord] = deque()
        need_pressed_rebuild = False
        sorted_ok = True
        for rec in self._records:
            if rec.removed_ms is not None and rec.removed_ms <= floor_ms:
                if self._drop_record_locked(rec):
                    need_pressed_rebuild = True
            else:
                if kept and rec.frame < kept[-1].frame:
                    sorted_ok = False
                kept.append(rec)
        self._records = kept
        self._frame_sorted = sorted_ok
        if need_pressed_rebuild:
            self._pressed.prune_missing(self._by_token)

    def _upsert_record_locked(self, exec_ms: int, ev: dict, tok: int) -> tuple[TrialRecord | None, bool]:
        rec = self._by_token.get(tok)
        if rec is not None:
            prev = rec.versions[-1][1] if rec.versions else None
            if prev is not None and not trial_exec_changed(ev, prev):
                return rec, False
            frozen = freeze_trial_exec(ev)
            if rec.versions and rec.versions[-1][0] == exec_ms:
                rec.versions[-1] = (exec_ms, frozen)
            else:
                if len(rec.versions) == self.max_versions_per_entry:
                    self._evicted = True
                rec.versions.append((exec_ms, frozen))
            if not rec.bars:
                bars = extract_bar_fields(ev)
                if bars:
                    self._record_bar_entry_locked(rec, exec_ms, bars)
            if frozen.get('presses'):
                self._pressed.add(rec)
            return rec, True

        frame = ev.get('frame', 0)
        if self._min_frame is not None and frame < self._min_frame:
            return None, False
        need_pressed_rebuild = False
        while len(self._records) >= self.max_entries:
            evicted = self._records.popleft()
            if self._drop_record_locked(evicted):
                need_pressed_rebuild = True
            self._evicted = True
        if need_pressed_rebuild:
            self._pressed.prune_missing(self._by_token)

        frozen = freeze_trial_exec(ev)
        versions: deque[tuple[int, dict]] = deque(maxlen=self.max_versions_per_entry)
        versions.append((exec_ms, frozen))
        bars_q: deque[tuple[int, dict]] = deque(maxlen=_MAX_OBS_PER_TRIAL)
        bars = extract_bar_fields(ev)
        if bars:
            bars_q.append((exec_ms, bars))
        rec = TrialRecord(
            token=tok, frame=frame, reason=ev.get('reason'),
            created_ms=exec_ms, versions=versions, bars=bars_q,
        )
        if self._records and frame < self._records[-1].frame:
            self._frame_sorted = False
        self._records.append(rec)
        self._by_token[tok] = rec
        if frozen.get('presses'):
            self._pressed.add(rec)
        return rec, True

    def _record_in_place_changes_locked(self, exec_ms: int, focus_events: Sequence[dict]) -> bool:
        dirty: list[tuple[dict, int]] = []
        seen_tok: set[int] = set()
        for ev, tok in self._watched:
            rec = self._by_token.get(tok)
            if rec is not None and (not rec.versions or trial_exec_changed(ev, rec.versions[-1][1])):
                dirty.append((ev, tok))
                seen_tok.add(tok)
        for ev in focus_events:
            tok = self._token_for_locked(ev, create=False)
            if tok is not None and tok not in seen_tok:
                rec = self._by_token.get(tok)
                if rec is not None and rec.versions and trial_exec_changed(ev, rec.versions[-1][1]):
                    dirty.append((ev, tok))
                    seen_tok.add(tok)
        if not dirty:
            return False
        if self._last_exec_ms is not None and exec_ms < self._last_exec_ms:
            return False
        for ev, tok in dirty:
            self._upsert_record_locked(exec_ms, ev, tok)
        self._watched = [(ev, tok) for ev, tok in self._watched if ev.get('state') in LIVE_STATES]
        for ev, tok in dirty:
            if ev.get('state') in LIVE_STATES and all(t != tok for _, t in self._watched):
                self._watched.append((ev, tok))
        self._advance_commit_clock_locked(exec_ms)
        return True

    def record_execution(self, exec_ms: int, history: Sequence[dict],
                         guard_trials: Sequence[dict] = (), *,
                         focus_events: Sequence[dict] = ()) -> bool:
        """Record trial execution-state changes incrementally at exact exec_ms; O(1) when unchanged."""
        if exec_ms < 0:
            return False
        with self._lock:
            nh, ng = len(history), len(guard_trials)
            if nh == 0 and ng == 0:
                if self._last_hist_len == 0 and self._last_guard_len == 0:
                    return False
                if self._last_exec_ms is not None and exec_ms < self._last_exec_ms:
                    return False
                for _, tok in self._live_tokens.values():
                    rec = self._by_token.get(tok)
                    if rec is not None and rec.removed_ms is None:
                        rec.removed_ms = exec_ms
                self._live_tokens.clear()
                self._watched.clear()
                self._last_hist_len = self._last_guard_len = 0
                self._last_hist_tail = self._last_guard_tail = None
                self._advance_commit_clock_locked(exec_ms)
                return True

            hist_tail = history[-1] if nh else None
            guard_tail = guard_trials[-1] if ng else None
            if (nh == self._last_hist_len and hist_tail is self._last_hist_tail
                    and ng == self._last_guard_len and guard_tail is self._last_guard_tail):
                return self._record_in_place_changes_locked(exec_ms, focus_events)

            if self._last_exec_ms is not None and exec_ms < self._last_exec_ms:
                return False

            known_recent = {id(t) for t in history}
            new_live_tokens: dict[int, tuple[dict, int]] = {}
            watched: list[tuple[dict, int]] = []

            def visit(ev: dict) -> None:
                tok = self._token_for_locked(ev, create=True)
                assert tok is not None
                new_live_tokens[id(ev)] = (ev, tok)
                self._upsert_record_locked(exec_ms, ev, tok)
                if ev.get('state') in LIVE_STATES:
                    watched.append((ev, tok))

            for ev in guard_trials:
                if id(ev) not in known_recent:
                    visit(ev)
            for ev in history:
                visit(ev)

            for ev_id, (_, tok) in self._live_tokens.items():
                if ev_id not in new_live_tokens:
                    rec = self._by_token.get(tok)
                    if rec is not None and rec.removed_ms is None:
                        rec.removed_ms = exec_ms

            self._live_tokens = new_live_tokens
            self._watched = watched
            self._last_hist_len, self._last_hist_tail = nh, hist_tail
            self._last_guard_len, self._last_guard_tail = ng, guard_tail
            self._advance_commit_clock_locked(exec_ms)
            return True

    def trim(self, first_frame: int) -> int:
        """Release all retained trial records strictly older than `first_frame`."""
        with self._lock:
            if self._min_frame is None or first_frame > self._min_frame:
                self._min_frame = first_frame
            removed = 0
            need_pressed_rebuild = False
            if self._frame_sorted:
                while self._records and self._records[0].frame < first_frame:
                    rec = self._records.popleft()
                    if self._drop_record_locked(rec):
                        need_pressed_rebuild = True
                    removed += 1
            else:
                kept: deque[TrialRecord] = deque()
                sorted_ok = True
                for rec in self._records:
                    if rec.frame < first_frame:
                        if self._drop_record_locked(rec):
                            need_pressed_rebuild = True
                        removed += 1
                    else:
                        if kept and rec.frame < kept[-1].frame:
                            sorted_ok = False
                        kept.append(rec)
                self._records = kept
                self._frame_sorted = sorted_ok
            if removed:
                self._evicted = True
                if need_pressed_rebuild:
                    self._pressed.prune_missing(self._by_token)
            return removed

    def latest_response_frame(self, last_frame: int, *, through_ms: int,
                              after_frame: int, reasons: frozenset[str]) -> int | None:
        """Incremental query for latest pressed response trial frame in (after_frame, last_frame] at <= through_ms."""
        with self._lock:
            if self._evicted_before_ms is not None and through_ms < self._evicted_before_ms:
                return None
            return self._pressed.latest_frame(
                last_frame, through_ms=through_ms, after_frame=after_frame, reasons=reasons,
            )

    def at(self, last_frame: int, *, through_ms: int, first_frame: int = 0) -> tuple[dict, ...]:
        """Return isolated trial snapshots with execution <= through_ms and frame in [first_frame, last_frame]."""
        with self._lock:
            if self._evicted_before_ms is not None and through_ms < self._evicted_before_ms:
                return ()
            matched: list[tuple[dict, dict | None]] = []
            frame_sorted = self._frame_sorted
            for rec in self._records:
                frame = rec.frame
                if frame > last_frame:
                    if frame_sorted:
                        break
                    continue
                if frame < first_frame:
                    continue
                base = rec.version_at(through_ms)
                if base is None:
                    continue
                matched.append((base, rec.bars_at(through_ms)))
        return tuple(materialize_trial(base, bars) for base, bars in matched)
