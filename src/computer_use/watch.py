"""Agent-owned observation task. Capture never waits on the model or emits actions."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import threading
import time

from src.runtime_cancellation import (
    CancellationRequested, combine_cancel_sources, raise_if_cancel_requested, sleep_with_cancel,
)
from src.tool_contracts import report_tool_progress
from .contracts import ComputerUseError
from .fast_actor import FastActorConfig, OpenAIResponsesFastVisionClient
from .fast_actor.review import InvalidReviewEvidence, check_frame_ids
from .fast_actor.turn_control import TurnCancellation
from .human_guard import GUARD_ERROR_REASONS, HumanInterruptToken, HumanOverrideDetector, Win32LowLevelInputMonitor
from .overlay_hud import DesktopOverlayHud
from .player_controls import ControlTimeline
from .timeline import Timeline, encode_frame, export_evidence, select_samples

_REVIEW_JOIN_TIMEOUT_SEC = 5.0


@dataclass(frozen=True)
class WatchOptions:
    fps: int
    duration_sec: int
    retention_sec: int
    question: str
    review_interval_sec: int
    max_reviews: int
    control_windows: tuple[dict, ...] = ()


@contextmanager
def observation_guard(token, window, review, player):
    monitor = Win32LowLevelInputMonitor(HumanOverrideDetector(token), player_edge=player.on_control)
    hud = DesktopOverlayHud()
    try:
        if not monitor.start():
            raise ComputerUseError('Cannot install observation input monitor.')
        mode = '只读 · GPT_GSL 分析' if review else '只读 · 本地采样'
        mode += f' · 操作关联 ×{len(player.sources)}'
        title = window.get('title') or str(window['id'])
        if not hud.start(token, label=f'{mode} | {title[:28]}', required=True):
            raise ComputerUseError('Cannot display stop HUD.')
        yield hud, player
    finally:
        monitor.stop()
        hud.close()


class WindowWatch:
    def __init__(self, task_id, window, options: WatchOptions, upstream, *, reviewer=None):
        self.task_id = task_id
        self.window = dict(window)
        self.options = options
        self.timeline = Timeline(options.retention_sec)
        self.token = HumanInterruptToken()
        self.cancel = self.token.combine(upstream)
        self.condition = threading.Condition()
        self.reviews = []
        self.question = options.question
        self.revision = 0
        self.calls = 0
        self.failure = None
        self.reviewer = reviewer
        self.started = 0.0
        self.hud = None

    def status(self):
        with self.condition:
            return dict(task_id=self.task_id, window_id=self.window['id'], read_only=True,
                        requested_fps=self.options.fps, **self.timeline.stats(),
                        review_enabled=bool(self.question), review_calls=self.calls,
                        review_revision=self.revision, reviews=list(self.reviews))

    def steer(self, question):
        with self.condition:
            raise_if_cancel_requested(self.cancel)
            if not self.question or self.calls >= self.options.max_reviews:
                raise ComputerUseError('No remaining authorized model reviews.')
            self.revision += 1
            self.question = question
            self.condition.notify_all()
            return {'revision': self.revision, 'remaining_calls': self.options.max_reviews - self.calls}

    def _wait_for_review_slot(self, last_revision: int) -> None:
        deadline = time.perf_counter() + self.options.review_interval_sec
        with self.condition:
            while True:
                raise_if_cancel_requested(self.cancel)
                if self.revision != last_revision:
                    return
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return
                self.condition.wait(min(0.05, remaining))

    def _review(self):
        try:
            reviewer = self.reviewer or OpenAIResponsesFastVisionClient(FastActorConfig())
            last_seq = 0
            # A correction may already have arrived before this thread started.
            last_revision = 0
            while self.calls < self.options.max_reviews:
                self._wait_for_review_slot(last_revision)
                with self.condition:
                    while self.timeline.total <= last_seq:
                        raise_if_cancel_requested(self.cancel)
                        self.condition.wait(.05)
                    raise_if_cancel_requested(self.cancel)
                    # Never enqueue a backlog. Sample the most recent interval, including
                    # changes during the previous inference, limited by ring capacity.
                    available = [x for x in self.timeline.frames if x.seq >= last_seq]
                    frames = select_samples(available, 4, True)
                    revision, question = self.revision, self.question
                    last_revision = revision
                    self.calls += 1
                started = time.perf_counter()
                review_cancel = TurnCancellation(self.cancel, self, revision)
                try:
                    result = reviewer.review(prompt_text=question, cancel=review_cancel, images=[
                        (f"Image window {self.window['id']}; {x.label()}", 'image/jpeg', x.encoded()) for x in frames
                    ])
                except (CancellationRequested, InvalidReviewEvidence) as exc:
                    # The built-in client can reject malformed evidence before returning it.
                    with self.condition:
                        raise_if_cancel_requested(self.cancel)
                        if review_cancel.invalidated:
                            continue
                        if isinstance(exc, CancellationRequested):
                            raise ComputerUseError(f'Unexpected model review cancellation: {exc}') from exc
                    raise
                with self.condition:
                    raise_if_cancel_requested(self.cancel)
                    if review_cancel.invalidated:
                        continue
                    check_frame_ids(result.frame_ids, len(frames))
                    last_seq = frames[-1].seq
                    self.reviews.append(dict(
                        revision=revision, summary=result.summary, finding=result.finding,
                        evidence_seq=[frames[i-1].seq for i in result.frame_ids],
                        samples=[x.metadata() for x in frames],
                        model_ms=round((time.perf_counter()-started)*1000),
                    ))
                    self.condition.notify_all()
        except Exception as exc:
            if not isinstance(exc, CancellationRequested) or not self.cancel.is_set():
                self.failure = exc
                self.token.trigger('review_error', 'Model review failed.')

    def _capture(self, service):
        prev = None
        next_report = 0
        while True:
            start = time.perf_counter()
            controls = self.player.snapshot(self.started, start)
            image, bounds = service.sample(self.window, self.cancel)
            captured = time.perf_counter()
            frame, prev = encode_frame(image, self.timeline.total+1, self.started, start, captured, prev, bounds, controls)
            with self.condition:
                raise_if_cancel_requested(self.cancel)
                self.timeline.append(frame)
                self.condition.notify_all()
            if captured >= next_report:
                report_tool_progress(self.status(), request_report=frame.seq == 1)
                next_report = captured + 1
            # A control edge can advance the next sample, never beyond the global 15 FPS cap.
            sleep_with_cancel(start + 1/15 - time.perf_counter(), self.cancel)
            deadline = start + 1/self.options.fps
            while (remaining := deadline - time.perf_counter()) > 0:
                raise_if_cancel_requested(self.cancel)
                if self.player.changed.wait(min(.05, remaining)):
                    break

    def run(self, service, owner):
        with service.observing(owner, self, self.cancel):
            targets = [self.window, *(service.backend.resolve(w) for w in self.options.control_windows)]
            if len({w['id'] for w in targets}) != len(targets):
                raise ComputerUseError('Control sources must be distinct from each other and the watched window.')
            player = ControlTimeline(targets, service.backend)
            with observation_guard(self.token, self.window, self.question, player) as session:
                self.hud, self.player = session
                return self._run_session(service)

    def _run_session(self, service):
        worker_stuck = False
        capture_error = None
        self.started = time.perf_counter()
        timer = threading.Timer(self.options.duration_sec, self.token.trigger, args=('duration',))
        timer.daemon = True
        worker = None
        timer.start()
        try:
            self.player.arm()
            if self.question:
                worker = threading.Thread(target=self._review, name='window-watch-review', daemon=True)
                worker.start()
            self._capture(service)
        except CancellationRequested as exc:
            if not self.token.is_triggered:
                capture_error = exc
        except Exception as exc:
            capture_error = exc
        finally:
            timer.cancel()
            self.token.trigger('closed')
            self.player.close()
            with self.condition:
                self.condition.notify_all()
            if worker is not None:
                worker.join(timeout=_REVIEW_JOIN_TIMEOUT_SEC)
                worker_stuck = worker.is_alive()
        reason = self.token.reason
        if reason in {'double_escape', 'hud_stop_button'} and capture_error is None:
            return dict(status='interrupted_by_user', interrupt_reason=reason,
                        capture_stopped=True, review_worker_stopped=not worker_stuck,
                        cleanup_status='incomplete' if worker_stuck else 'complete')
        if worker_stuck:
            error = 'Model review did not acknowledge cancellation in time.'
            if isinstance(capture_error, CancellationRequested):
                reason = 'upstream'
            elif capture_error is not None:
                reason = 'capture_error'
                error = f'{type(capture_error).__name__}: {capture_error}. {error}'
            elif reason in GUARD_ERROR_REASONS:
                error = f'{self.token.detail} {error}'
            return dict(status='cancellation_failed', interrupt_reason=reason,
                        capture_stopped=True, review_worker_stopped=False, cleanup_status='incomplete',
                        error=error)
        if capture_error is not None:
            raise capture_error
        if reason in GUARD_ERROR_REASONS:
            raise ComputerUseError(self.token.detail)
        if self.failure is not None:
            raise self.failure
        if reason == 'skill_deactivated':
            return {'status': 'stopped', 'reason': reason, **self.status()}
        if reason == 'duration' and not self.timeline.total:
            raise ComputerUseError('Observation expired without any captured frames.')
        return {'status': 'success', 'reason': reason, **self.status()}

    def read(self, *, seconds, end_seq, limit, keyframes, wait_for, after, wait_seconds, directory: Path | None,
             upstream):
        cancel = combine_cancel_sources(self.cancel, upstream)
        deadline = time.perf_counter() + wait_seconds
        with self.condition:
            while True:
                raise_if_cancel_requested(cancel)
                ready = (wait_for == 'none' or
                         (wait_for == 'frame' and self.timeline.total > after) or
                         (wait_for == 'review' and len(self.reviews) > after) or
                         (wait_for == 'finding' and any(r['finding'] for r in self.reviews[after:])))
                remaining = deadline - time.perf_counter()
                if ready or remaining <= 0:
                    break
                self.condition.wait(min(.1, remaining))
            payload = dict(status='success', ready=ready, **self.status())
            if not ready or not (limit or directory):
                return payload
            frames = self.timeline.interval(seconds, end_seq)
            payload.update(interval_count=len(frames), first_seq=frames[0].seq, last_seq=frames[-1].seq)
        if directory:
            payload['archive_path'] = str(export_evidence(directory, frames, self.window['id'], cancel))
        if limit:
            payload.update(kind='computer_use_state', screenshots=[
                dict(image_order=i, id=f'history-{self.task_id}-{frame.seq}', window={'id': self.window['id']},
                     **frame.metadata(), mime_type='image/jpeg', base64_image=frame.encoded())
                for i, frame in enumerate(select_samples(frames, limit, keyframes), 1)
            ])
        raise_if_cancel_requested(cancel)
        return payload
