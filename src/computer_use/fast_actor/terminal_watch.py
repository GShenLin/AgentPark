"""Dedicated low-latency watcher loop for previously verified terminal screens.

Runs vision computation lock-free outside engine.condition, then atomically re-validates focus,
pause, valid_from, interrupts, and control_epoch under engine.condition before advancing watcher
state or committing a confirmed enter/exit transition.
"""
from __future__ import annotations

from collections import deque
from time import perf_counter

import numpy as np

TERMINAL_WATCH_INTERVAL_SEC = 0.035


class TerminalWatchStats:
    """Compact runtime telemetry for the decoupled terminal-screen watcher."""

    def __init__(self) -> None:
        self.sampled = 0
        self.discontinuities = 0
        self.stale_epoch = 0
        self.invalidated = 0
        self.costs: deque[float] = deque(maxlen=2048)
        self.ages: deque[float] = deque(maxlen=2048)
        self.commit_waits: deque[float] = deque(maxlen=64)
        self.commit_ages: deque[float] = deque(maxlen=64)

    def record(self, *, cost_ms: float, age_ms: float) -> None:
        self.sampled += 1
        self.costs.append(cost_ms)
        self.ages.append(age_ms)

    def record_commit(self, *, ready_to_commit_ms: float, capture_to_commit_ms: float) -> None:
        self.commit_waits.append(ready_to_commit_ms)
        self.commit_ages.append(capture_to_commit_ms)

    def snapshot(self) -> dict:
        def distribution(data: deque[float]) -> list[float]:
            return [round(float(v), 2) for v in np.percentile(data, [50, 95])] if data else []

        out = dict(
            sampled=self.sampled,
            discontinuities=self.discontinuities,
            stale_epoch=self.stale_epoch,
            invalidated=self.invalidated,
            cost_ms_p50_p95=distribution(self.costs),
            capture_to_ready_ms_p50_p95=distribution(self.ages),
        )
        if self.commit_ages:
            out['ready_to_commit_ms_p50_p95'] = distribution(self.commit_waits)
            out['capture_to_commit_ms_p50_p95'] = distribution(self.commit_ages)
        return out


def _is_paused(engine, writer) -> bool:
    pause_token = getattr(engine, 'pause_token', None)
    return bool(
        getattr(engine, 'awaiting_foreground', False)
        or (pause_token is not None and getattr(pause_token, 'is_paused', False))
        or writer is None
        or writer.paused_at is not None
    )


def observe_terminal_screens(
    episode,
    engine,
    detector,
    *,
    interval_sec: float = TERMINAL_WATCH_INTERVAL_SEC,
) -> None:
    """Poll latest verified frames lock-free at low latency for confirmed terminal screens."""
    if not episode.terminal_screens.has_references:
        return
    stats = episode.terminal_watch_stats
    previous = -1
    last_time: float | None = None
    last_ms: int | None = None
    prior_epoch = None
    prior_fg_waits: int | None = None
    prior_interrupts: int | None = None
    prior_valid_from: float | None = None
    live_active = False
    segment = 0

    def _break_continuity() -> None:
        nonlocal segment, last_ms, last_time
        segment += 1
        last_ms = None
        last_time = None
        episode.terminal_screens.on_discontinuity()
        stats.discontinuities += 1

    prev_dedicated = episode._terminal_watcher_dedicated
    episode._terminal_watcher_dedicated = True
    try:
        while not engine.cancel.is_set():
            with engine.condition:
                frame, signal, writer = engine.latest_frame, engine.signal, engine.scheduler
                paused = _is_paused(engine, writer)
                fg_waits = getattr(engine, 'foreground_waits', 0)
                interrupts = getattr(writer, 'interrupts', 0) if writer is not None else 0
                valid_from = getattr(engine, 'valid_from', None)
                if paused:
                    if live_active:
                        live_active = False
                        _break_continuity()
                        prior_fg_waits = fg_waits
                        prior_interrupts = interrupts
                        prior_valid_from = valid_from
                        if writer is not None:
                            prior_epoch = writer.control_epoch
                    engine.condition.wait(0.01)
                    continue
                cur_epoch = writer.control_epoch
                boundary_changed = bool(
                    prior_epoch is not None
                    and (
                        cur_epoch is not prior_epoch
                        or fg_waits != prior_fg_waits
                        or interrupts != prior_interrupts
                        or valid_from != prior_valid_from
                    )
                )
                pre_valid = bool(valid_from is not None and frame is not None and frame.captured < valid_from)
                throttled = bool(
                    not boundary_changed
                    and last_time is not None
                    and frame is not None
                    and frame.captured - last_time < interval_sec
                )
                if not frame or not signal or frame.seq != signal.seq or frame.seq <= previous or pre_valid or throttled:
                    wait_s = 0.01
                    if frame and signal and frame.seq == signal.seq and frame.seq > previous and not pre_valid and throttled:
                        wait_s = min(0.01, max(0.002, interval_sec - (frame.captured - last_time)))
                    engine.condition.wait(wait_s)
                    continue
                snap_epoch = cur_epoch
                snap_fg = fg_waits
                snap_int = interrupts
                snap_valid_from = valid_from
                preferred_ref_idx = episode.terminal_screens._match_ref_idx
                previous = frame.seq

            started = perf_counter()
            bgr = detector.viewport(frame.pixels)
            informative, best_idx, best_score = episode.terminal_screens.inspect_frame(
                bgr, preferred_ref_idx=preferred_ref_idx,
            )
            ready_now = perf_counter()
            stats.record(cost_ms=(ready_now - started) * 1000, age_ms=(ready_now - frame.captured) * 1000)

            with engine.condition:
                cur_writer = engine.scheduler
                cur_paused = _is_paused(engine, cur_writer)
                cur_fg = getattr(engine, 'foreground_waits', 0)
                cur_int = getattr(cur_writer, 'interrupts', 0) if cur_writer is not None else 0
                cur_valid_from = getattr(engine, 'valid_from', None)
                epoch_changed = bool(
                    cur_writer is None or snap_epoch.is_set() or cur_writer.control_epoch is not snap_epoch
                )
                invalidated = bool(
                    engine.cancel.is_set()
                    or epoch_changed
                    or cur_paused
                    or cur_fg != snap_fg
                    or cur_int != snap_int
                    or cur_valid_from != snap_valid_from
                )
                if invalidated:
                    if epoch_changed:
                        stats.stale_epoch += 1
                    stats.invalidated += 1
                    live_active = False
                    _break_continuity()
                    prior_epoch = cur_writer.control_epoch if cur_writer is not None else prior_epoch
                    prior_fg_waits = cur_fg
                    prior_interrupts = cur_int
                    prior_valid_from = cur_valid_from
                    continue

                if prior_epoch is None:
                    prior_epoch = snap_epoch
                    prior_fg_waits = snap_fg
                    prior_interrupts = snap_int
                    prior_valid_from = snap_valid_from
                elif (
                    snap_epoch is not prior_epoch
                    or snap_fg != prior_fg_waits
                    or snap_int != prior_interrupts
                    or snap_valid_from != prior_valid_from
                ):
                    _break_continuity()
                    prior_epoch = snap_epoch
                    prior_fg_waits = snap_fg
                    prior_interrupts = snap_int
                    prior_valid_from = snap_valid_from

                ms = round((frame.captured - engine.origin) * 1000)
                if last_ms is not None and ms <= last_ms:
                    continue
                if last_ms is not None and ms - last_ms > episode.terminal_screens.continuous_gap_ms:
                    segment += 1
                    stats.discontinuities += 1
                last_ms = ms
                last_time = frame.captured
                live_active = True

                terminal_match = episode.terminal_screens.advance(
                    frame.seq,
                    ms,
                    segment,
                    informative=informative,
                    best_idx=best_idx,
                    best_score=best_score,
                )
                if terminal_match is not None:
                    episode.commit_terminal_match_locked(
                        terminal_match,
                        signal,
                        cur_writer,
                        engine,
                        reset_clock=False,
                        ready_ts=ready_now,
                    )
    finally:
        episode._terminal_watcher_dedicated = prev_dedicated
