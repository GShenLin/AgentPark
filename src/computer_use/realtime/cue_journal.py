"""Bounded two-axis snapshot journal for cue_events (execution ms + sensor frame) and cue diagnostics."""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from threading import Lock

from .cue_diagnostics import merge_dispatch_skips
from .cue_diagnostics_journal import CueDiagnosticsJournal, DEFAULT_MAX_DIAGNOSTIC_ENTRIES
from .horizon_contracts import clone_journal_value, copy_journal_entry

DEFAULT_CUE_JOURNAL_LIMIT = 256
DEFAULT_CUE_JOURNAL_EVENTS = 64
_MAX_OBS_PER_EVENT = 16

_OBS_KEYS = frozenset({'observed_bars', 'settled_bars'})
_LIVE_STATES = frozenset({'active', 'suspended', 'resumed'})
_MISSING = object()


def _exec_changed(event: dict, frozen: dict) -> bool:
    non_obs = 0
    for key, val in event.items():
        if key in _OBS_KEYS:
            continue
        non_obs += 1
        prev = frozen.get(key, _MISSING)
        if prev is _MISSING or prev != val:
            return True
    return non_obs != len(frozen)


def _freeze_exec_event(event: dict) -> dict:
    # Exclude observed_bars / settled_bars (tracked on the observation seq axis).
    return {
        k: clone_journal_value(v)
        for k, v in event.items()
        if k not in _OBS_KEYS
    }


def _materialize_cue(base: dict, obs_bars: dict | None, set_bars: dict | None) -> dict:
    out = copy_journal_entry(base)
    if obs_bars is not None:
        out['observed_bars'] = clone_journal_value(obs_bars)
    if set_bars is not None:
        out['settled_bars'] = clone_journal_value(set_bars)
    return out


class CueEventJournal:
    """Retain bounded immutable cue_events and cue_diagnostics snapshots with stable event identity."""

    def __init__(self, *, max_snapshots: int = DEFAULT_CUE_JOURNAL_LIMIT,
                 max_events: int = DEFAULT_CUE_JOURNAL_EVENTS,
                 max_diagnostics: int = DEFAULT_MAX_DIAGNOSTIC_ENTRIES):
        if isinstance(max_snapshots, bool) or not isinstance(max_snapshots, int) or max_snapshots <= 0:
            raise ValueError(f'max_snapshots must be a positive int, got {max_snapshots!r}.')
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events <= 0:
            raise ValueError(f'max_events must be a positive int, got {max_events!r}.')
        self.max_snapshots = max_snapshots
        self.max_events = max_events
        self._lock = Lock()
        self._next_token = 1
        self._live_tokens: dict[int, tuple[dict, int]] = {}
        self._retained_by_id: dict[int, tuple[int, int | None, int | None, int | None]] = {}
        self._id_by_token: dict[int, int] = {}
        self._token_refcount: dict[int, int] = {}
        self._exec_history: deque[tuple[int, tuple[tuple[int, dict], ...]]] = deque(maxlen=max_snapshots)
        self._last_snapshot: tuple[tuple[int, dict], ...] = ()
        self._last_by_token: dict[int, dict] = {}
        self._last_len: int = 0
        self._last_tail: dict | None = None
        self._watched: list[tuple[dict, int]] = []
        self._obs_history: dict[int, deque[tuple[int, dict | None, dict | None]]] = {}
        self._last_obs_sig: tuple[int, int, int] | None = None
        self._diag = CueDiagnosticsJournal(max_entries=max_diagnostics)
        self._evicted = False

    def clear(self) -> None:
        with self._lock:
            self._live_tokens.clear()
            self._retained_by_id.clear()
            self._id_by_token.clear()
            self._token_refcount.clear()
            self._exec_history.clear()
            self._last_snapshot = ()
            self._last_by_token.clear()
            self._last_len = 0
            self._last_tail = None
            self._watched.clear()
            self._obs_history.clear()
            self._last_obs_sig = None
            self._diag.clear()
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

    def _resolve_obs_token_locked(self, event: dict) -> int | None:
        """Resolve an event to its existing execution-referenced token without pinning evicted dicts."""
        ev_id = id(event)
        existing = self._live_tokens.get(ev_id)
        if existing is not None and existing[0] is event:
            tok = existing[1]
            return tok if self._token_refcount.get(tok, 0) > 0 else None
        retained = self._retained_by_id.get(ev_id)
        if retained is not None:
            tok, r_frame, r_policy, r_idx = retained
            if (self._token_refcount.get(tok, 0) > 0
                    and event.get('frame') == r_frame
                    and event.get('policy') == r_policy
                    and event.get('cue_index') == r_idx):
                return tok
        return None

    def _adjust_refcounts_locked(self, added: tuple[tuple[int, dict], ...],
                                 removed: tuple[tuple[int, dict], ...] | None) -> None:
        counts = self._token_refcount
        for tok, _ in added:
            counts[tok] = counts.get(tok, 0) + 1
        if removed:
            for tok, _ in removed:
                rem = counts.get(tok, 0) - 1
                if rem <= 0:
                    counts.pop(tok, None)
                    self._obs_history.pop(tok, None)
                    old_id = self._id_by_token.pop(tok, None)
                    if old_id is not None:
                        ret = self._retained_by_id.get(old_id)
                        if ret is not None and ret[0] == tok:
                            self._retained_by_id.pop(old_id, None)
                else:
                    counts[tok] = rem

    def record_diagnostics(self, seq: int, policy: int, raw_diagnostics: Sequence[dict]) -> bool:
        """Record immutable raw cue diagnostics (including explicit empty) keyed by sample seq and policy."""
        with self._lock:
            return self._diag.record(seq, policy, raw_diagnostics)

    def trim_diagnostics(self, min_seq: int) -> int:
        """Release retained cue diagnostic snapshots strictly older than `min_seq`."""
        with self._lock:
            return self._diag.trim(min_seq)

    def record_observation(self, obs_seq: int, event: dict | None) -> bool:
        """Record isolated observed_bars/settled_bars snapshots under the source sensor frame."""
        if event is None or obs_seq < 0:
            return False
        obs_bars = event.get('observed_bars')
        set_bars = event.get('settled_bars')
        if obs_bars is None and set_bars is None:
            return False
        with self._lock:
            token = self._resolve_obs_token_locked(event)
            if token is None:
                return False
            sig = (token, id(obs_bars), id(set_bars))
            if sig == self._last_obs_sig:
                return False
            cloned_obs = clone_journal_value(obs_bars) if obs_bars is not None else None
            cloned_set = clone_journal_value(set_bars) if set_bars is not None else None
            hist = self._obs_history.get(token)
            if hist is None:
                hist = deque(maxlen=_MAX_OBS_PER_EVENT)
                self._obs_history[token] = hist
            elif hist[-1][1] == cloned_obs and hist[-1][2] == cloned_set:
                self._last_obs_sig = sig
                return False
            if hist and obs_seq < hist[-1][0]:
                return False
            if hist and hist[-1][0] == obs_seq:
                hist[-1] = (obs_seq, cloned_obs, cloned_set)
            else:
                hist.append((obs_seq, cloned_obs, cloned_set))
            self._last_obs_sig = sig
            return True

    def record_execution(self, exec_ms: int, events: Sequence[dict], *,
                         focus_events: Sequence[dict] = ()) -> bool:
        """Record execution-state changes at exact exec_ms; O(1) zero-allocation when unchanged."""
        if exec_ms < 0:
            return False
        with self._lock:
            n = len(events)
            if n == 0:
                if self._last_len == 0:
                    return False
                if self._exec_history and exec_ms < self._exec_history[-1][0]:
                    return False
                self._commit_exec_locked(exec_ms, (), {}, {}, 0, None, ())
                return True

            tail = events[-1]
            if n == self._last_len and tail is self._last_tail:
                changed = False
                for ev, tok in self._watched:
                    frozen = self._last_by_token.get(tok)
                    if frozen is None or _exec_changed(ev, frozen):
                        changed = True
                        break
                if not changed:
                    for ev in focus_events:
                        tok = self._token_for_locked(ev, create=False)
                        if tok is not None:
                            frozen = self._last_by_token.get(tok)
                            if frozen is not None and _exec_changed(ev, frozen):
                                changed = True
                                break
                if not changed:
                    return False

            if self._exec_history and exec_ms < self._exec_history[-1][0]:
                return False

            start = max(0, n - self.max_events)
            prior = self._last_by_token
            new_items: list[tuple[int, dict]] = []
            new_by_token: dict[int, dict] = {}
            new_live_tokens: dict[int, tuple[dict, int]] = {}
            watched: list[tuple[dict, int]] = []
            for idx in range(start, n):
                ev = events[idx]
                tok = self._token_for_locked(ev, create=True)
                assert tok is not None
                new_live_tokens[id(ev)] = (ev, tok)
                prev = prior.get(tok)
                frozen = prev if (prev is not None and not _exec_changed(ev, prev)) else _freeze_exec_event(ev)
                new_items.append((tok, frozen))
                new_by_token[tok] = frozen
                state = ev.get('state')
                if state in _LIVE_STATES:
                    watched.append((ev, tok))
            self._commit_exec_locked(
                exec_ms, tuple(new_items), new_by_token, new_live_tokens,
                n, tail, watched,
            )
            return True

    def _commit_exec_locked(self, exec_ms: int, snapshot: tuple[tuple[int, dict], ...],
                            by_token: dict[int, dict], live_tokens: dict[int, tuple[dict, int]],
                            count: int, tail: dict | None,
                            watched: Sequence[tuple[dict, int]]) -> None:
        for ev_id, (ev, tok) in self._live_tokens.items():
            if ev_id not in live_tokens and self._token_refcount.get(tok, 0) > 0:
                self._retained_by_id[ev_id] = (tok, ev.get('frame'), ev.get('policy'), ev.get('cue_index'))
                self._id_by_token[tok] = ev_id
        for ev_id in live_tokens:
            self._retained_by_id.pop(ev_id, None)
        self._last_snapshot = snapshot
        self._last_by_token = by_token
        self._live_tokens = live_tokens
        self._last_len = count
        self._last_tail = tail
        self._watched = list(watched)
        removed: tuple[tuple[int, dict], ...] | None = None
        if self._exec_history and self._exec_history[-1][0] == exec_ms:
            removed = self._exec_history[-1][1]
            self._exec_history[-1] = (exec_ms, snapshot)
        else:
            if len(self._exec_history) == self.max_snapshots:
                self._evicted = True
                removed = self._exec_history[0][1]
            self._exec_history.append((exec_ms, snapshot))
        self._adjust_refcounts_locked(snapshot, removed)

    def _select_locked(self, snap: tuple[tuple[int, dict], ...], *,
                       max_seq: int | None, limit: int | None) -> list[tuple[dict, dict | None, dict | None]]:
        if not snap:
            return []
        matched: list[tuple[dict, dict | None, dict | None]] = []
        for tok, base in snap:
            if max_seq is not None and base.get('frame', 0) > max_seq:
                continue
            obs_bars = set_bars = None
            hist = self._obs_history.get(tok)
            if hist:
                if max_seq is None:
                    _, obs_bars, set_bars = hist[-1]
                else:
                    for recorded_seq, ob, sb in reversed(hist):
                        if recorded_seq <= max_seq:
                            obs_bars, set_bars = ob, sb
                            break
            matched.append((base, obs_bars, set_bars))
        if limit is not None and len(matched) > limit:
            return matched[-limit:]
        return matched

    def at(self, seq: int, *, through_ms: int, limit: int | None = None) -> tuple[dict, ...]:
        """Return isolated cue_events with execution <= through_ms and sensor readings <= seq."""
        with self._lock:
            matched: list[tuple[dict, dict | None, dict | None]] = []
            for recorded_ms, snap in reversed(self._exec_history):
                if recorded_ms <= through_ms:
                    matched = self._select_locked(snap, max_seq=seq, limit=limit)
                    break
        return tuple(_materialize_cue(base, ob, sb) for base, ob, sb in matched)

    def latest(self, *, limit: int | None = None) -> tuple[dict, ...]:
        """Return isolated newest published cue_events across the active episode."""
        with self._lock:
            matched = self._select_locked(self._last_snapshot, max_seq=None, limit=limit)
        return tuple(_materialize_cue(base, ob, sb) for base, ob, sb in matched)

    def diagnostics_at(self, seq: int, *, through_ms: int) -> tuple[dict, ...]:
        """Return isolated cue diagnostics merged with <= seq & <= through_ms events for that policy."""
        with self._lock:
            diag_entry = self._diag.at(seq)
            if diag_entry is None or not diag_entry[1]:
                return ()
            snap: tuple[tuple[int, dict], ...] = ()
            for recorded_ms, items in reversed(self._exec_history):
                if recorded_ms <= through_ms:
                    snap = items
                    break
            events = tuple(base for _, base in snap if base.get('frame', 0) <= seq)
        policy, raw = diag_entry
        merged = merge_dispatch_skips(raw, events, policy)
        return tuple(copy_journal_entry(r) for r in merged)

    def diagnostics_latest(self) -> tuple[dict, ...]:
        """Return isolated newest cue diagnostics merged with newest published cue_events."""
        with self._lock:
            diag_entry = self._diag.latest()
            if diag_entry is None or not diag_entry[1]:
                return ()
            events = tuple(base for _, base in self._last_snapshot)
        policy, raw = diag_entry
        merged = merge_dispatch_skips(raw, events, policy)
        return tuple(copy_journal_entry(r) for r in merged)
