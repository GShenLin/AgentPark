"""Unified review execution lifecycle, immediate interruption attribution, and safe client cleanup."""
from __future__ import annotations

from typing import Any

from src.runtime_cancellation import CancellationRequested
from .review_diagnostics import (
    EpisodeReviewRecorder,
    active_review_recorder,
    capture_study_trace,
    finalize_review_cancellation,
    finalize_review_failure,
    finalize_review_success,
)
from .review_transport_classify import read_pending_close_error


def close_review_client(
    client: Any,
    recorder: EpisodeReviewRecorder,
    *,
    primary_exc: BaseException | None,
) -> None:
    """Close ``client`` once and consume any deferred close error under one cleanup boundary.

    Uses strict ``is not None`` checks (never ``bool(exc)``) so custom exception
    ``__bool__`` implementations cannot drop or replace cleanup/primary errors.
    """
    close_exc: Exception | None = None
    try:
        client.close()
    except Exception as exc:
        close_exc = exc

    pending_close: Exception | None = None
    read_exc: Exception | None = None
    if close_exc is None:
        pending_close, read_exc = read_pending_close_error(client)

    if close_exc is not None:
        failure: Exception | None = close_exc
    elif pending_close is not None:
        failure = pending_close
    else:
        failure = read_exc
    if failure is None:
        if primary_exc is None:
            prior = recorder.take_prior_close_failure()
            if prior is not None:
                prior_exc, prior_reason, src_call, src_stage = prior
                recorder.set_terminal_close_context(
                    prior_exc, reason=prior_reason, source_call=src_call, source_stage=src_stage,
                )
                recorder.mark_phase('client_close')
                raise prior_exc
        return
    if primary_exc is None:
        if read_exc is not None:
            recorder.set_terminal_close_context(read_exc, reason='close_error_read_failed')
        else:
            recorder.set_terminal_close_context(failure, reason='client_close_failed')
        recorder.mark_phase('client_close')
        raise failure
    if read_exc is not None:
        recorder.record_close_error(read_exc, reason='close_error_read_failed')
    else:
        recorder.record_close_error(failure, reason='client_close_failed')


def capture_interruption_reason(
    cancel: Any,
    token: Any,
    review_cancel: Any,
    recorder: EpisodeReviewRecorder | None = None,
) -> str:
    """Safely capture observable interruption cause once without letting observer faults override cancellation."""
    try:
        token_reason = token.reason
    except Exception as diag_exc:
        if recorder is not None:
            recorder.record_diagnostic_error('cancel_reason_capture', diag_exc)
        token_reason = None
    if type(token_reason) is str and token_reason:
        return token_reason
    if token_reason is not None and type(token_reason) is not str and recorder is not None:
        recorder.record_diagnostic_error('cancel_reason_capture', TypeError('invalid_token_reason'))
    try:
        is_cancelled = bool(cancel.is_set())
    except Exception as diag_exc:
        if recorder is not None:
            recorder.record_diagnostic_error('cancel_reason_capture', diag_exc)
        is_cancelled = False
    if is_cancelled:
        return 'review_cancelled'
    try:
        is_expired = bool(review_cancel.expired)
    except Exception as diag_exc:
        if recorder is not None:
            recorder.record_diagnostic_error('cancel_reason_capture', diag_exc)
        is_expired = False
    if is_expired:
        return 'review_expired'
    return 'review_interrupted'


def run_campaign_review(
    campaign: Any,
    actor: Any,
    result: Any,
    metadata: dict[str, Any],
    review_client: Any,
    row: dict[str, Any],
    state: dict[str, Any],
    *,
    report_progress: Any,
) -> None:
    """Execute whole-round review with immediate interruption attribution and safe cleanup."""
    recorder = EpisodeReviewRecorder()
    recorder.bind_interruption_source(
        lambda: capture_interruption_reason(campaign.cancel, campaign.run.token, campaign.review_cancel, recorder)
    )
    interruption_reason: str | None = None
    try:
        with active_review_recorder(recorder):
            # Retain the double-Esc stop throughout analysis, without holding a desktop lease.
            with actor.human_guard.session(campaign.review_cancel, token=campaign.run.token):
                client: Any = None
                primary_exc: BaseException | None = None
                try:
                    recorder.mark_phase('client_init')
                    client = review_client()
                    recorder.bind_client(client)
                    if actor.attempt.study.pages:
                        with capture_study_trace(recorder, client=client):
                            row['study'] = actor.attempt.study.read(client, campaign.bindings, campaign.review_cancel)
                        recorder.mark_phase('study_save')
                        row['bindings'] = campaign.bindings.report(campaign.scene.controls, actor.attempt.binding_start)
                        campaign.bindings.save()
                    recorder.mark_phase('guide_prepare')
                    public = campaign.guide.choices(campaign.strategy.answers) if campaign.options.public_guide else None
                    recorder.mark_phase('prepare')
                    director = getattr(campaign, 'director', None)
                    review_goal = campaign.run.goal + (director.assignment('review') if director else '')
                    report = campaign.strategy.learn(
                        episode=actor.attempt.episode, result=result,
                        assistance=metadata, options=campaign.options,
                        goal=review_goal, client=client,
                        cancel=campaign.review_cancel, guide_choices=public,
                        round_index=len(campaign.rounds), round_budget=campaign.options.rounds,
                    )
                    campaign._publish_review(row, state, report)
                    finalize_review_success(recorder, row, state, report)
                except CancellationRequested as exc:
                    primary_exc = exc
                    interruption_reason = recorder.capture_cancellation_reason(exc)
                    raise
                except BaseException as exc:
                    primary_exc = exc
                    raise
                finally:
                    if client is not None:
                        close_review_client(client, recorder, primary_exc=primary_exc)
                recorder.mark_phase('post_commit')
                campaign.stop = campaign._can_continue(result, row['review'])
                if not campaign.stop:
                    campaign.query = row['review'].get('research_request')
                row['transition'] = campaign.stop or 'continue'
                report_progress(
                    dict(
                        state='mission_reviewed', round=row['round'],
                        status=result.status, transition=row['transition'],
                        renewal=row['review'].get('renewal'),
                    ),
                    request_report=True,
                )
    except CancellationRequested as exc:
        campaign.stop = interruption_reason or recorder.capture_cancellation_reason(exc)
        finalize_review_cancellation(recorder, row, state, campaign.stop)
    except Exception as exc:
        campaign.stop = 'review_failed'
        finalize_review_failure(recorder, row, state, exc)
