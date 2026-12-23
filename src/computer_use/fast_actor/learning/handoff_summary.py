"""Semantic model-facing summarization for learning campaign handoffs.

Full diagnostic timelines remain lossless in the local `detail_file` written by
`receipt.handoff()`. This module projects `learning` onto a bounded, explicit
summary schema so outer operators always receive terminal state, per-round
outcomes/failures, the latest actionable debrief, overall counts, and local
diagnostic paths without exceeding tool delivery limits.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

MAX_SUMMARY_ROUNDS = 12
MAX_LOADED_MAP_NAMES = 8
MAX_RECENT_RULES = 3
MAX_RECENT_INCIDENTS = 2

_ROUND_CORE_KEYS = (
    'round status actor_status summary actor_summary transition error '
    'review_state input_deadline_reached steps decisions elapsed_ms'
)
_GOAL_VERIFICATION_KEYS = (
    'status verified verdict visible_facts goal_alignment '
    'missing_or_contradicting cited_sources error'
)
_ACTIONABLE_DEBRIEF_KEYS = 'outcome evidence_frame terminal_evidence evidence hypothesis uncertainty change'
_DEBRIEF_PLAN_KEYS = 'objective tactic verify abandon_if'
_FRAME_TRACE_KEYS = 'enabled status reason dir meta_path close_reason last_frame last_ms last_error'
_FRAME_TRACE_CORE_COUNTS = (
    'frames_written', 'jpegs_written', 'retained_jpegs', 'edges_written',
    'decisions_written', 'retained_decision_jpegs',
)
_FRAME_TRACE_ANOMALY_COUNTS = (
    'dropped_samples', 'dropped_edges', 'dropped_decisions', 'dropped_after_close',
    'dropped_decisions_writer_exited', 'aborted_decisions_on_timeout',
    'aborted_decisions_on_error', 'blocked_decisions_locked_segments',
    'missing_jpegs', 'missing_decision_jpegs', 'decode_error_decision_jpegs',
    'capped_decision_jpegs', 'evicted_decision_jpegs', 'evicted_decision_segments',
    'write_errors', 'prune_errors', 'inputs_truncated',
)
_LOADED_CATALOG_FLAGS = (
    ('move_catalog', 'validated'),
    ('player_mechanics', 'verified'),
    ('rules', 'eligible'),
)


def _select(obj: dict[str, Any], keys: str) -> dict[str, Any]:
    return {k: obj[k] for k in keys.split() if k in obj}


def _is_primitive(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _count_flag(items: list[Any], field: str) -> int:
    return sum(bool(item.get(field)) for item in items if isinstance(item, dict))


def _count_values(items: list[Any], field: str) -> dict[str, int]:
    counts = Counter(
        str(item.get(field))
        for item in items
        if isinstance(item, dict) and item.get(field) is not None
    )
    return dict(sorted(counts.items()))


def summarize_loaded(loaded: Any) -> Any:
    """Reduce loaded archive catalogs to overall counts while keeping scalar metadata."""
    if not isinstance(loaded, dict):
        return loaded
    catalog_flags = dict(_LOADED_CATALOG_FLAGS)
    out: dict[str, Any] = {}
    for key, value in loaded.items():
        if _is_primitive(value):
            out[key] = value
        elif key in catalog_flags and isinstance(value, list):
            flag = catalog_flags[key]
            out[key] = {'total': len(value), flag: _count_flag(value, flag)}
        elif key == 'maps' and isinstance(value, list):
            if len(value) <= MAX_LOADED_MAP_NAMES and all(isinstance(v, str) for v in value):
                out[key] = list(value)
            else:
                out[key] = {
                    'total': len(value),
                    'recent': [v for v in value[-MAX_LOADED_MAP_NAMES:] if isinstance(v, str)],
                }
        elif isinstance(value, list):
            if len(value) <= MAX_LOADED_MAP_NAMES and all(_is_primitive(v) for v in value):
                out[key] = list(value)
            else:
                out[key] = {'total': len(value)}
        elif isinstance(value, dict):
            nested = {k: v for k, v in value.items() if _is_primitive(v)}
            nested.update({f'{k}_count': len(v) for k, v in value.items() if isinstance(v, list)})
            out[key] = nested
    return out


def summarize_advisory(advisory: Any) -> Any:
    """Replace unbounded per-choice short_evidence timelines with explicit counters."""
    if not isinstance(advisory, dict):
        return advisory
    out = _select(advisory, 'requests completed delivered graph_guidance_hits error')
    for list_key in ('short_deliveries', 'short_used', 'short_dispatched'):
        val = advisory.get(list_key)
        if isinstance(val, list):
            out[f'{list_key}_count'] = len(val)
    evidence = advisory.get('short_evidence')
    if isinstance(evidence, list):
        out['short_evidence_count'] = len(evidence)
        if evidence:
            statuses = _count_values(evidence, 'status')
            if statuses:
                out['short_status_counts'] = statuses
            out['short_considered_count'] = _count_flag(evidence, 'considered')
            out['short_installed_count'] = _count_flag(evidence, 'installed')
    return out


def summarize_review(review: Any, *, include_actionable_debrief: bool) -> Any:
    """Keep actionable debrief on the latest reviewed round and semantic counts everywhere."""
    if not isinstance(review, dict):
        return review
    out = _select(review, 'status id error')
    motor = review.get('motor')
    if isinstance(motor, list) and motor:
        motor_summary: dict[str, Any] = {'total': len(motor)}
        outcomes = _count_values(motor, 'outcome')
        if outcomes:
            motor_summary['outcomes'] = outcomes
        out['motor_summary'] = motor_summary
    gaps = [loss for loss in (review.get('loss_timing') or []) if isinstance(loss, dict) and loss.get('actor_gap')]
    if gaps:
        out['losses_without_input_count'] = len(gaps)
        if include_actionable_debrief:
            gap_frames = [loss['frame'] for loss in gaps[-3:] if 'frame' in loss]
            if gap_frames:
                out['losses_without_input_frames'] = gap_frames
    transitions = review.get('resource_transitions')
    if isinstance(transitions, list) and transitions:
        out['resource_transitions_count'] = len(transitions)
    moves = review.get('move_catalog')
    if isinstance(moves, list) and moves:
        out['move_learning'] = {
            'known': len(moves),
            'validated': _count_flag(moves, 'validated'),
            'recent_trials_count': sum(len(m.get('recent_trials') or ()) for m in moves if isinstance(m, dict)),
        }
    debrief = review.get('debrief')
    if isinstance(debrief, dict) and debrief:
        if include_actionable_debrief:
            compact_debrief = _select(debrief, _ACTIONABLE_DEBRIEF_KEYS)
            plan = debrief.get('plan')
            if isinstance(plan, dict) and plan:
                compact_plan = _select(plan, _DEBRIEF_PLAN_KEYS)
                if compact_plan:
                    compact_debrief['plan'] = compact_plan
            out['debrief'] = compact_debrief
        elif 'outcome' in debrief:
            out['debrief'] = _select(debrief, 'outcome evidence_frame')
    return out


def summarize_teaching(teaching: Any, *, is_latest: bool) -> Any:
    """Keep teaching counts on every round and concise recent rules only on the latest round."""
    if not isinstance(teaching, dict):
        return teaching
    events = teaching.get('events') if isinstance(teaching.get('events'), list) else []
    rules = teaching.get('rules') if isinstance(teaching.get('rules'), list) else []
    out: dict[str, Any] = {
        'event_count': len(events),
        'unread': teaching.get('unread', 0),
        'pending_teachings': teaching.get('pending_teachings', 0),
        'rule_count': len(rules),
        'verified_rules': _count_flag(rules, 'verified'),
    }
    if is_latest and rules:
        recent = [_select(r, 'id control intent verified hypothesis') for r in rules[-MAX_RECENT_RULES:] if isinstance(r, dict)]
        if recent:
            out['recent_rules'] = recent
    return out


def summarize_frame_trace(frame_trace: Any) -> Any:
    """Preserve frame_trace location, status, and concise counts."""
    if not isinstance(frame_trace, dict):
        return frame_trace
    out = _select(frame_trace, _FRAME_TRACE_KEYS)
    if out.get('last_error') is None and 'last_error' in out:
        out.pop('last_error')
    counts = frame_trace.get('counts')
    if isinstance(counts, dict):
        compact = {k: counts[k] for k in _FRAME_TRACE_CORE_COUNTS if k in counts}
        compact.update({k: counts[k] for k in _FRAME_TRACE_ANOMALY_COUNTS if counts.get(k)})
        if compact:
            out['counts'] = compact
    return out


def summarize_navigation(row: dict[str, Any], timing: dict[str, Any]) -> dict[str, Any] | None:
    raw_nav = row.get('navigation')
    if not timing and not isinstance(raw_nav, dict):
        return None
    nav = dict(raw_nav) if isinstance(raw_nav, dict) else {}
    if timing:
        revs = timing.get('review_ms') or []
        nav.update(
            stillness_stops=timing.get('stillness_stops', 0),
            stuck_events=timing.get('stuck_events', 0),
            max_idle_ms=timing.get('max_idle_ms', 0),
            review_ms_p50=sorted(revs)[len(revs) // 2] if revs else None,
            handoffs=len(timing.get('movement_handoffs') or ()),
        )
    return nav


def summarize_short_actor(timing: dict[str, Any], *, is_latest: bool) -> dict[str, Any] | None:
    choices = timing.get('timing_choices') if isinstance(timing.get('timing_choices'), list) else []
    opps = timing.get('guard_opportunities') if isinstance(timing.get('guard_opportunities'), list) else []
    if not choices and not opps:
        return None
    out: dict[str, Any] = {
        'choices_count': len(choices),
        'armed_choices': sum(isinstance(c, dict) and c.get('status') == 'armed' for c in choices),
        'opportunities_count': len(opps),
        'scheduled_opportunities': sum(isinstance(o, dict) and o.get('status') == 'scheduled' for o in opps),
    }
    if is_latest and choices and isinstance(choices[-1], dict):
        out['last_choice'] = _select(choices[-1], 'frame status used_note delivery_ms elapsed_ms guard_armed')
    return out


def summarize_local_responses(timing: dict[str, Any], *, is_latest: bool) -> dict[str, Any] | None:
    events = timing.get('trials') if isinstance(timing.get('trials'), list) else []
    if not events:
        return None
    out: dict[str, Any] = {
        'retained': len(events),
        'with_presses': _count_flag(events, 'presses'),
        'busy': sum(isinstance(e, dict) and e.get('state') == 'busy' for e in events),
    }
    if is_latest and isinstance(events[-1], dict):
        out['last'] = _select(events[-1], 'reason state presses first_press_delay_ms blocked_by')
    return out


def summarize_incidents(row: dict[str, Any], *, is_latest: bool) -> dict[str, Any] | None:
    raw = row.get('incidents')
    if not isinstance(raw, list) or not raw:
        return None
    adopted = [e['lesson'] for e in raw if isinstance(e, dict) and e.get('status') == 'adopted' and isinstance(e.get('lesson'), dict)]
    if not adopted:
        return None
    out: dict[str, Any] = {'adopted_count': len(adopted)}
    if is_latest:
        out['recent'] = [_select(lesson, 'state evidence_frame next_test') for lesson in adopted[-MAX_RECENT_INCIDENTS:]]
    return out


def _latest_reviewed_index(rows: list[Any]) -> int | None:
    for idx in range(len(rows) - 1, -1, -1):
        row = rows[idx]
        review = row.get('review') if isinstance(row, dict) else None
        if isinstance(review, dict) and (review.get('debrief') or review.get('status')):
            return idx
    return None


def summarize_round(
    row: dict[str, Any],
    *,
    is_latest: bool,
    include_actionable_debrief: bool,
    decision_evidence_fn,
) -> dict[str, Any]:
    item = _select(row, _ROUND_CORE_KEYS)
    if 'advisory' in row:
        item['advisory'] = summarize_advisory(row['advisory'])
    if 'goal_verification' in row and isinstance(row['goal_verification'], dict):
        item['goal_verification'] = _select(row['goal_verification'], _GOAL_VERIFICATION_KEYS)
    if 'review' in row:
        item['review'] = summarize_review(row['review'], include_actionable_debrief=include_actionable_debrief)
    if 'teaching' in row:
        item['teaching'] = summarize_teaching(row['teaching'], is_latest=is_latest)

    selections = row.get('selections') if isinstance(row.get('selections'), list) else []
    timing = row.get('local_timing') if isinstance(row.get('local_timing'), dict) else {}

    nav = summarize_navigation(row, timing)
    if nav is not None:
        item['navigation'] = nav
    if timing.get('frame_trace'):
        item['frame_trace'] = summarize_frame_trace(timing['frame_trace'])
    short_actor = summarize_short_actor(timing, is_latest=is_latest)
    if short_actor is not None:
        item['short_actor'] = short_actor
    local_responses = summarize_local_responses(timing, is_latest=is_latest)
    if local_responses is not None:
        item['local_responses'] = local_responses
    if is_latest and selections:
        evidence = decision_evidence_fn(selections)
        if evidence.get('prior_reviews') or evidence.get('live_advice'):
            item['decision_evidence'] = evidence

    item['actor'] = {
        'lesson_uses': sum(isinstance(v, dict) and v.get('lesson') is not None for v in selections),
        'adopted': sum(isinstance(v, dict) and v.get('adopted') is True for v in selections),
        'armed_loss': _count_flag(selections, 'armed_loss'),
        'player_assisted': _count_flag(selections, 'player_assisted_before'),
    }
    incidents = summarize_incidents(row, is_latest=is_latest)
    if incidents is not None:
        item['incidents'] = incidents
    bindings = row.get('bindings')
    updates = bindings.get('updates') if isinstance(bindings, dict) else ()
    item['learned_controls'] = sorted({
        e['control'] for e in (updates or ()) if isinstance(e, dict) and e.get('accepted') and 'control' in e
    })
    return item


def summarize_learning(
    learning: dict[str, Any],
    *,
    decision_evidence_fn,
    max_rounds: int = MAX_SUMMARY_ROUNDS,
) -> dict[str, Any]:
    """Build the compact model-facing `learning` section for `receipt.handoff()`."""
    summary = _select(learning, 'stop elapsed_ms steps decisions')
    if 'loaded' in learning:
        summary['loaded'] = summarize_loaded(learning['loaded'])

    all_rounds = learning.get('rounds') if isinstance(learning.get('rounds'), list) else []
    summary['round_count'] = len(all_rounds)
    if all_rounds:
        outcomes = _count_values(all_rounds, 'status')
        if outcomes:
            summary['round_outcomes'] = outcomes
        summary['reviewed_rounds'] = sum(
            isinstance(r, dict) and isinstance(r.get('review'), dict) for r in all_rounds
        )

    window = all_rounds[-max_rounds:] if max_rounds > 0 else []
    omitted = len(all_rounds) - len(window)
    if omitted > 0:
        summary['omitted_rounds'] = omitted

    latest_reviewed_idx = _latest_reviewed_index(window)
    if latest_reviewed_idx is not None and isinstance(window[latest_reviewed_idx], dict):
        round_num = window[latest_reviewed_idx].get('round')
        if round_num is not None:
            summary['latest_reviewed_round'] = round_num

    summary['rounds'] = [
        summarize_round(
            row,
            is_latest=(idx == len(window) - 1),
            include_actionable_debrief=(idx == latest_reviewed_idx),
            decision_evidence_fn=decision_evidence_fn,
        )
        for idx, row in enumerate(window)
        if isinstance(row, dict)
    ]
    return summary
