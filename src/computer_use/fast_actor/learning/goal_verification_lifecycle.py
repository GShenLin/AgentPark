"""Lifecycle helpers for post-release goal verification: precheck, cleanup, and interruption classification."""
from __future__ import annotations

import inspect
from typing import Any, Callable, Literal

from src.runtime_cancellation import CancellationRequested, is_cancel_requested
from ..turn_control import RevisionSource, RunCancellation, TurnCancellation
from .goal_contracts import GoalVerificationRecord, make_unverified_record
from .goal_error_format import append_close_error_note, format_close_errors

GoalInterruptionStatus = Literal['verification_cancelled', 'verification_expired', 'skipped']
GoalInterruption = tuple[str, GoalInterruptionStatus, str | None]
_MISSING = object()


def precheck_goal_verification(
    *, cancel: Any, token: Any, review_cancel: Any, steering_changed: bool, advisor_error: Any,
) -> tuple[str, Literal['verification_cancelled', 'verification_expired', 'skipped'], str] | None:
    if cancel.is_set():
        stop = token.reason or 'cancelled'
        return stop, 'verification_cancelled', f'Run was cancelled before independent goal verification ({stop}).'
    if review_cancel is not None and review_cancel.is_set():
        if review_cancel.expired:
            return 'goal_verification_expired', 'verification_expired', 'Review grace period expired before independent goal verification.'
        return 'goal_verification_cancelled', 'verification_cancelled', 'Goal verification was cancelled before running.'
    if steering_changed:
        return 'steered', 'skipped', 'User steering changed the task before independent goal verification.'
    if advisor_error:
        return 'advisor_error', 'skipped', 'Parallel advisor reported an error; goal not verified.'
    return None


def _sample_live_interruption(
    *,
    cancel: Any,
    token: Any,
    review_cancel: Any,
    steering_changed: Callable[[], bool],
) -> GoalInterruption | None:
    if token.reason:
        return token.reason, 'verification_cancelled', None
    if cancel.is_set():
        return 'cancelled', 'verification_cancelled', None
    if review_cancel is not None:
        if type(review_cancel) is RunCancellation:
            if review_cancel.token is not token and review_cancel.token.is_triggered:
                stop = review_cancel.token.reason or 'goal_verification_cancelled'
                return stop, 'verification_cancelled', None
            if review_cancel.source is not cancel and is_cancel_requested(review_cancel.source):
                return 'cancelled', 'verification_cancelled', None
            if review_cancel.expired:
                return 'goal_verification_expired', 'verification_expired', None
            if review_cancel.progress is not None and review_cancel.progress.is_set():
                return 'goal_verification_cancelled', 'verification_cancelled', None
        else:
            if getattr(review_cancel, 'expired', False):
                return 'goal_verification_expired', 'verification_expired', None
            if review_cancel.is_set():
                return 'goal_verification_cancelled', 'verification_cancelled', None
    if steering_changed():
        return 'steered', 'skipped', 'User steering changed the task before goal verification completed.'
    return None


def classify_goal_interruption(
    *, cancel: Any, token: Any, review_cancel: Any, steering_changed: bool = False,
) -> GoalInterruption:
    sampled = _sample_live_interruption(
        cancel=cancel,
        token=token,
        review_cancel=review_cancel,
        steering_changed=lambda: steering_changed,
    )
    if sampled is not None:
        return sampled
    return 'goal_verification_cancelled', 'verification_cancelled', None


class GoalVerificationCancellation(TurnCancellation):
    """Per-verification cooperative cancel scope that latches the first confirmed interruption."""

    def __init__(
        self,
        *,
        cancel: Any,
        token: Any,
        review_cancel: Any,
        steering: RevisionSource,
        revision: int,
    ) -> None:
        base_cancel = review_cancel if review_cancel is not None else cancel
        super().__init__(base_cancel, steering, revision)
        self._cancel = cancel
        self._token = token
        self._review_cancel = review_cancel
        self._captured: GoalInterruption | None = None

    @property
    def captured(self) -> GoalInterruption | None:
        return self._captured

    def _sample_interruption(self) -> GoalInterruption | None:
        if self._captured is not None:
            return self._captured
        sampled = _sample_live_interruption(
            cancel=self._cancel,
            token=self._token,
            review_cancel=self._review_cancel,
            steering_changed=lambda: self.invalidated,
        )
        if sampled is not None:
            self._captured = sampled
        return self._captured

    def capture_if_interrupted(self) -> GoalInterruption | None:
        return self._sample_interruption()

    def capture_cancellation(self) -> GoalInterruption:
        captured = self._sample_interruption()
        if captured is not None:
            return captured
        self._captured = ('goal_verification_cancelled', 'verification_cancelled', None)
        return self._captured

    def interruption_after_cleanup(self) -> tuple[str, GoalInterruptionStatus, str] | None:
        captured = self._sample_interruption()
        if captured is None:
            return None
        stop, v_status, reason = captured
        return stop, v_status, reason or f'Independent goal verification did not finish ({stop}).'

    def is_set(self) -> bool:
        return self._sample_interruption() is not None

    def check(self) -> None:
        captured = self._sample_interruption()
        if captured is not None:
            raise CancellationRequested(f'Goal verification interrupted ({captured[0]}).')


def _consume_stored_close_error(client: Any) -> Exception | None:
    declared = inspect.getattr_static(client, 'consume_close_error', _MISSING) is not _MISSING
    if not declared:
        if inspect.getattr_static(type(client), '__getattr__', _MISSING) is _MISSING:
            return None
        try:
            consume = getattr(client, 'consume_close_error')
        except AttributeError:
            return None
        except Exception as exc:
            return exc
    else:
        try:
            consume = getattr(client, 'consume_close_error')
        except Exception as exc:
            return exc
    if not callable(consume):
        return None
    try:
        err = consume()
    except Exception as exc:
        return exc
    return err if isinstance(err, Exception) else None


def close_client_once(
    client: Any,
    close_stage: str,
    *,
    primary_exc: BaseException | None,
    secondary_close_errors: list[tuple[str, Exception]],
    cancel_scope: GoalVerificationCancellation | None = None,
) -> Exception | None:
    """Close client once, latch first interruption after direct close, and collect retained close errors."""
    raised: Exception | None = None
    try:
        client.close()
    except Exception as exc:
        raised = exc
    if primary_exc is None and cancel_scope is not None:
        if isinstance(raised, CancellationRequested):
            cancel_scope.capture_cancellation()
        else:
            cancel_scope.capture_if_interrupted()
    stored = _consume_stored_close_error(client)
    if primary_exc is None and cancel_scope is not None:
        if isinstance(stored, CancellationRequested):
            cancel_scope.capture_cancellation()
        else:
            cancel_scope.capture_if_interrupted()
    close_errors: list[Exception] = []
    if raised is not None:
        close_errors.append(raised)
    if stored is not None and all(stored is not existing for existing in close_errors):
        close_errors.append(stored)
    if not close_errors:
        return None
    if primary_exc is None:
        cancel_exc = next((err for err in close_errors if isinstance(err, CancellationRequested)), None)
        if cancel_exc is not None:
            for extra in close_errors:
                if extra is not cancel_exc:
                    secondary_close_errors.append((close_stage, extra))
            return cancel_exc
        first, *rest = close_errors
        for extra in rest:
            secondary_close_errors.append((close_stage, extra))
        return first
    for err in close_errors:
        secondary_close_errors.append((close_stage, err))
    return None


def make_interrupted_goal_record(
    *,
    row: dict[str, Any],
    stop: str,
    status: Literal['verification_cancelled', 'verification_expired', 'skipped'],
    actor_claim: str,
    available_sources: tuple[Any, ...],
    descriptor: dict[str, str] | None,
    close_errors: list[tuple[str, Exception]],
    base_reason: str | None = None,
) -> GoalVerificationRecord:
    err = append_close_error_note(stop, close_errors)
    close_note = format_close_errors(close_errors)
    reason = base_reason or f'Independent goal verification did not finish ({stop}).'
    missing = (
        f'{reason.rstrip(".")}; close failed ({close_note}).'
        if close_note else reason
    )
    if close_errors:
        row['error'] = err
    return make_unverified_record(
        status=status, actor_claim=actor_claim,
        missing_or_contradicting=missing,
        available_sources=available_sources, error=err, verifier=descriptor,
    )
