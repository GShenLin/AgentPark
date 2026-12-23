"""Bounded structured-review execution loop with actual-attempt counting, cancellation, and expiry."""
from __future__ import annotations

from typing import Any, Callable

from pydantic import ValidationError

from src.runtime_cancellation import CancellationRequested
from .structured_review_trace import (
    StructuredReviewExpired,
    StructuredReviewTrace,
    begin_structured_review_context,
    clear_active_trace_error_ref,
)
from .vision_response import VisualResponseError


def run_structured_review(
    name: str,
    result_type: type[Any],
    instructions: str,
    description: str,
    *,
    prompt_text: str,
    images: list[tuple[str, str, str]],
    cancel: Any,
    request_fn: Callable[..., str],
    annotate_schema: Callable[[dict[str, Any]], None],
    build_tool_prompt: Callable[[str, str, Exception, int], str],
    build_validation_prompt: Callable[..., str],
    build_grounding_prompt: Callable[..., str],
    constrain: Callable[[dict[str, Any]], None] | None = None,
    validate: Callable[[Any], None] | None = None,
    max_attempts: int = 4,
    on_trace: Callable[[StructuredReviewTrace], None] | None = None,
) -> Any:
    """Execute up to `max_attempts` structured-output attempts with truthful retry counting."""
    trace, classifier, should_stop_retry = begin_structured_review_context(name, max_attempts)
    if on_trace is not None:
        on_trace(trace)
    try:
        trace.check_cancel(cancel)
        trace.last_stage = 'setup'
        parameters = result_type.model_json_schema()
        if constrain:
            constrain(parameters)
        annotate_schema(parameters)
        tool = dict(
            type='function',
            name=name,
            strict=True,
            description=description,
            parameters=parameters,
        )
        prompt = prompt_text
        for attempt in range(max_attempts):
            trace.check_cancel(cancel)
            if attempt > 0 and should_stop_retry is not None and should_stop_retry():
                trace.outcome = 'expired'
                raise StructuredReviewExpired()
            arguments: str | None = None
            phase = 'request'
            trace.attempts = attempt + 1
            if attempt > 0:
                trace.retries += 1
            trace.last_stage = 'request'
            clear_active_trace_error_ref()
            try:
                arguments = request_fn(
                    instructions=instructions,
                    tool=tool,
                    prompt_text=prompt,
                    images=images,
                    cancel=cancel,
                )
                phase = 'schema_validation'
                trace.last_stage = phase
                result = result_type.model_validate_json(arguments)
                if validate is not None:
                    phase = 'grounding_validation'
                    trace.last_stage = phase
                    validate(result)
                clear_active_trace_error_ref()
                trace.outcome = 'repaired' if trace.retries > 0 else 'succeeded'
                return result
            except CancellationRequested:
                trace.outcome = 'cancelled'
                raise
            except VisualResponseError as exc:
                trace.record_error(attempt + 1, 'tool_response', exc, classifier)
                if attempt >= max_attempts - 1:
                    trace.outcome = 'failed'
                    raise
                trace.check_cancel(cancel)
                if should_stop_retry is not None and should_stop_retry():
                    trace.outcome = 'expired'
                    raise StructuredReviewExpired() from exc
                trace.last_stage = 'retry_prompt'
                prompt = build_tool_prompt(prompt_text, name, exc, attempt)
            except ValidationError as exc:
                trace.record_error(attempt + 1, phase, exc, classifier)
                if phase != 'schema_validation' or attempt >= max_attempts - 1:
                    trace.outcome = 'failed'
                    raise
                trace.check_cancel(cancel)
                if should_stop_retry is not None and should_stop_retry():
                    trace.outcome = 'expired'
                    raise StructuredReviewExpired() from exc
                trace.last_stage = 'retry_prompt'
                prompt = build_validation_prompt(
                    prompt_text, name, parameters, exc, attempt, previous_arguments=arguments,
                )
            except ValueError as exc:
                trace.record_error(attempt + 1, phase, exc, classifier)
                if phase != 'grounding_validation' or attempt >= max_attempts - 1:
                    trace.outcome = 'failed'
                    raise
                trace.check_cancel(cancel)
                if should_stop_retry is not None and should_stop_retry():
                    trace.outcome = 'expired'
                    raise StructuredReviewExpired() from exc
                trace.last_stage = 'retry_prompt'
                prompt = build_grounding_prompt(
                    prompt_text, name, exc, attempt, previous_arguments=arguments,
                )
            except Exception as exc:
                trace.record_error(attempt + 1, phase, exc, classifier)
                trace.outcome = 'failed'
                raise
    except CancellationRequested:
        clear_active_trace_error_ref()
        trace.outcome = 'cancelled'
        raise
    except StructuredReviewExpired:
        clear_active_trace_error_ref()
        trace.outcome = 'expired'
        raise
    except Exception:
        if trace.outcome == 'running':
            trace.outcome = 'failed'
        raise
    finally:
        if trace.outcome == 'running':
            trace.outcome = 'failed'
