"""Separate the model-facing handoff from the local diagnostic timeline."""
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from .decision_timing import build_subsequent_timing, index_selections
from .goal_contracts import (
    GoalVerificationRecord,
    format_verification_error,
    make_unverified_record,
    outcome_summary,
    row_status_for_verification,
)
from .handoff_summary import summarize_learning


def select(obj, keys):
    return {k: obj[k] for k in keys.split() if k in obj}


def local_timing(reflex: dict) -> dict:
    """Keep each attempt's sensor and dispatch evidence when the outer run advances."""
    result = select(reflex, 'evaluated_fps expired_plans policy_ready_ms capture_intervals_ms review_ms stillness_stops stillness_events stuck_events max_idle_ms movement_handoffs reflex_triggers cue_events cue_diagnostics visual_events withheld_states chunk_waits policy_timings')
    perception = reflex.get('perception')
    if perception:
        result.update(select(perception, 'sampled retrieval damage_replay interception appearance indexed_moves impact_plans indexed_prefixes indexed_tracks forecasts trials capture_to_ready_ms_p50_p95 key_prompts timing_choices guard_opportunities frame_trace terminal_matches terminal_watch'))
    return result


def short_advice(timing):
    """Trace a planner note through evaluation, installation and actual input."""
    updates = []
    for choice in timing.get('timing_choices', []):
        source = choice.get('advice_source')
        if source is None:
            continue
        status = choice['status']
        used = bool(choice.get('used_note'))
        applies = used and status == 'armed' and choice.get('applied_frame') is not None
        actual = [e for e in timing.get('trials', []) if applies
                  and e.get('actor_frame') == choice['frame'] and e.get('presses')]
        complete = [e for e in actual if e['state'] == 'finished' and not e.get('yielded')
                    and all(e['presses'].get(key) for key in (e['control'], e.get('companion')) if key)]
        updates.append(dict(source=source, choice_frame=choice['frame'], status=status,
                            delivery_ms=choice.get('delivery_ms'), inferred_ms=choice.get('elapsed_ms'),
                            considered=used, installed=applies, presses=len(actual), complete=len(complete),
                            trial_frames=[e['frame'] for e in complete]))
    return dict(short_deliveries=[v['source'] for v in updates],
                short_used=[v['source'] for v in updates if v['installed']],
                short_dispatched=[v['source'] for v in updates if v['complete']],
                short_evidence=updates)


def decisions_with_evidence(selections):
    """Surface consequential historical uses separately from new advisor suggestions."""
    by_decision, duplicates = index_selections(selections)
    evidence = {}
    for key, label in [('lesson', 'prior_reviews'), ('adopted', 'live_advice')]:
        events = [v for v in selections if isinstance(v, dict) and v.get(key)]
        ranked = sorted(events, key=lambda v: (bool(v.get('subsequent_credited')), v['decision']), reverse=True)
        items = []
        for v in ranked[:2]:
            entry = select(v, 'decision summary lesson adopted advice_source subsequent_effect '
                              'subsequent_evidence subsequent_credited player_assisted_after')
            timing = build_subsequent_timing(v, by_decision, duplicates)
            if timing is not None:
                entry['subsequent_timing'] = timing
            items.append(entry)
        evidence[label] = items
    return evidence


def apply_learning_outcome(payload: dict[str, Any]) -> dict[str, Any]:
    """Enforce live-learning receipt truth: never report status='success' without verified acceptance."""
    learning = payload.get('learning')
    if not isinstance(learning, dict):
        return payload
    actor_reported_done = (
        payload.get('actor_status') == 'completed'
        or payload.get('status') == 'success'
    )
    if not actor_reported_done:
        return payload

    out = dict(payload)
    raw_claim = str(out.get('actor_summary') or out.get('summary') or '').strip()
    if raw_claim:
        out['actor_summary'] = raw_claim[:240]

    rounds = learning.get('rounds')
    has_last_round = isinstance(rounds, list) and bool(rounds) and isinstance(rounds[-1], dict)
    top_gv = out.get('goal_verification')
    round_gv = rounds[-1].get('goal_verification') if has_last_round else None

    raw_stop = learning.get('stop')
    stop = raw_stop.strip() if isinstance(raw_stop, str) and raw_stop.strip() else None
    record: GoalVerificationRecord | None = None
    if top_gv is not None and round_gv is not None and top_gv != round_gv:
        err = 'Contradictory top-level and last-round goal_verification records.'
        record = make_unverified_record(
            status='verification_failed',
            actor_claim=raw_claim,
            missing_or_contradicting=err,
            error=err,
        )
    else:
        raw_gv = top_gv if top_gv is not None else round_gv
        if raw_gv is not None:
            if not isinstance(raw_gv, dict):
                err = f'Stored goal verification must be a dict, got {type(raw_gv).__name__}.'
                record = make_unverified_record(
                    status='verification_failed',
                    actor_claim=raw_claim,
                    missing_or_contradicting=err,
                    error=err,
                )
            else:
                try:
                    record = GoalVerificationRecord.model_validate(raw_gv)
                except (ValidationError, ValueError, TypeError) as exc:
                    err = format_verification_error(exc)
                    record = make_unverified_record(
                        status='verification_failed',
                        actor_claim=raw_claim,
                        missing_or_contradicting=f'Stored goal verification failed contract validation: {err}',
                        error=err,
                    )
    if record is None:
        reason = stop or 'missing_verification'
        record = make_unverified_record(
            status='skipped',
            actor_claim=raw_claim,
            missing_or_contradicting=f'Independent goal verification did not complete ({reason}).',
            error=reason,
        )

    record_dict = record.model_dump()
    out['goal_verification'] = record_dict
    row_status = row_status_for_verification(record, stop)
    if record.verified:
        out['status'] = 'success'
    else:
        out['status'] = row_status if row_status in ('interrupted_by_user', 'stopped') else 'unverified'
    out['summary'] = outcome_summary(record, stop)

    # Reconcile the terminal round without mutating the caller's input payload so top-level and
    # last-round goal_verification never contradict each other and invalid drafts cannot leak.
    if has_last_round:
        out_learning = dict(learning)
        out_rounds = list(rounds)
        last_row = dict(out_rounds[-1])
        last_row['goal_verification'] = record_dict
        last_row['status'] = row_status
        last_row['summary'] = out['summary']
        if out.get('actor_status') is not None:
            last_row.setdefault('actor_status', out['actor_status'])
        if out.get('actor_summary'):
            last_row.setdefault('actor_summary', out['actor_summary'])
        if record.error and not last_row.get('error'):
            last_row['error'] = record.error
        out_rounds[-1] = last_row
        out_learning['rounds'] = out_rounds
        out['learning'] = out_learning
    return out


def handoff(payload: dict, root: Path) -> dict:
    payload = apply_learning_outcome(payload)
    learning = payload['learning']
    folder = root/'runs'/learning['loaded']['application']
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(uuid4().hex+'.json')
    record = {k: v for k, v in payload.items() if k != 'screenshots'}
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf8')
    temp.replace(path)
    out = select(payload, 'status actor_status summary actor_summary goal_verification steps_executed llm_turns elapsed_ms live interrupt_reason '
                          'confirmation_reason kind screenshots window observation_id computer_use')
    out['detail_file'] = str(path)
    out['trace'] = payload['trace'][-6:]
    out['assistance'] = select(payload['assistance'], 'requests completed delivered discarded error')
    summary = summarize_learning(learning, decision_evidence_fn=decisions_with_evidence)
    if summary['rounds'] and summary['rounds'][-1].get('input_deadline_reached') and out.get('status') == 'stopped':
        out['summary'] = 'Round input limit reached. Controls released. Check learning for the separate review result.'
    out['learning'] = summary
    return out
