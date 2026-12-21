"""Separate the model-facing handoff from the local diagnostic timeline."""
import json
from pathlib import Path
from uuid import uuid4


def select(obj, keys):
    return {k: obj[k] for k in keys.split() if k in obj}


def local_timing(reflex: dict) -> dict:
    """Keep each attempt's sensor and dispatch evidence when the outer run advances."""
    result = select(reflex, 'evaluated_fps expired_plans policy_ready_ms capture_intervals_ms review_ms stillness_stops stillness_events stuck_events max_idle_ms movement_handoffs reflex_triggers cue_events cue_diagnostics visual_events withheld_states')
    perception = reflex.get('perception')
    if perception:
        result.update(select(perception, 'sampled retrieval damage_replay interception appearance indexed_moves impact_plans indexed_prefixes indexed_tracks forecasts trials capture_to_ready_ms_p50_p95 key_prompts timing_choices guard_opportunities'))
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
    evidence = {}
    for key, label in [('lesson', 'prior_reviews'), ('adopted', 'live_advice')]:
        events = [v for v in selections if v.get(key)]
        ranked = sorted(events, key=lambda v: (bool(v.get('subsequent_credited')), v['decision']), reverse=True)
        evidence[label] = [select(v, 'decision summary lesson adopted advice_source subsequent_effect '
                                     'subsequent_evidence subsequent_credited player_assisted_after')
                           for v in ranked[:2]]
    return evidence


def handoff(payload: dict, root: Path) -> dict:
    learning = payload['learning']
    folder = root/'runs'/learning['loaded']['application']
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(uuid4().hex+'.json')
    record = {k: v for k, v in payload.items() if k != 'screenshots'}
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf8')
    temp.replace(path)
    out = select(payload, 'status actor_status summary steps_executed llm_turns elapsed_ms live interrupt_reason '
                          'confirmation_reason kind screenshots window observation_id computer_use')
    out['detail_file'] = str(path)
    out['trace'] = payload['trace'][-6:]
    out['assistance'] = select(payload['assistance'], 'requests completed delivered discarded error')
    summary = select(learning, 'loaded stop elapsed_ms steps decisions')
    summary['round_count'] = len(learning['rounds'])
    summary['rounds'] = []
    for row in learning['rounds'][-3:]:
        item = select(row, 'round status summary transition error review_state input_deadline_reached steps decisions elapsed_ms advisory navigation')
        if 'review' in row:
            review = row['review']
            item['review'] = select(review, 'status id error motor')
            gaps = [loss for loss in review.get('loss_timing', []) if loss.get('actor_gap')]
            if gaps:
                item['review']['losses_without_input'] = gaps[-3:]
            if review.get('resource_transitions'):
                item['review']['resource_transitions'] = review['resource_transitions'][-6:]
            if review.get('move_catalog'):
                moves = review['move_catalog']
                item['review']['move_learning'] = dict(known=len(moves),
                    validated=sum(m['validated'] for m in moves),
                    recent_trials=[t for m in moves for t in m['recent_trials']][-3:])
            item['review']['debrief'] = select(review.get('debrief', {}), 'outcome evidence uncertainty change')
        if 'teaching' in row:
            teaching = row['teaching']
            item['teaching'] = dict(events=teaching['events'][-3:], unread=teaching['unread'],
                                    pending_teachings=teaching['pending_teachings'],
                                    learned=teaching['rules'][-3:])
        selections = row.get('selections', [])
        timing = row.get('local_timing', {})
        if timing:
            revs = timing.get('review_ms') or []
            p50 = sorted(revs)[len(revs) // 2] if revs else None
            nav = dict(item.get('navigation') or {})
            nav.update(
                stillness_stops=timing.get('stillness_stops', 0),
                stuck_events=timing.get('stuck_events', 0),
                max_idle_ms=timing.get('max_idle_ms', 0),
                review_ms_p50=p50,
                handoffs=len(timing.get('movement_handoffs') or ()),
            )
            item['navigation'] = nav
        if timing.get('timing_choices'):
            item['short_actor'] = dict(choices=timing['timing_choices'][-3:],
                                       opportunities=timing['guard_opportunities'][-6:])
        events = timing.get('trials', [])
        if events:
            item['local_responses'] = dict(
                retained=len(events), with_presses=sum(bool(e['presses']) for e in events),
                busy=sum(e['state'] == 'busy' for e in events),
                last=select(events[-1], 'reason state presses first_press_delay_ms blocked_by'))
        item['decision_evidence'] = decisions_with_evidence(selections)
        item['actor'] = dict(lesson_uses=sum(v.get('lesson') is not None for v in selections),
                             adopted=sum(v.get('adopted') is True for v in selections),
                             armed_loss=sum(bool(v.get('armed_loss')) for v in selections),
                             player_assisted=sum(bool(v.get('player_assisted_before')) for v in selections))
        item['incidents'] = [e['lesson'] for e in row.get('incidents', [])
                             if e['status'] == 'adopted' and 'lesson' in e][-2:]
        item['learned_controls'] = sorted({e['control'] for e in row['bindings']['updates'] if e['accepted']})
        summary['rounds'].append(item)
    if summary['rounds'] and summary['rounds'][-1].get('input_deadline_reached') and out.get('status') == 'stopped':
        out['summary'] = 'Round input limit reached. Controls released. Check learning for the separate review result.'
    out['learning'] = summary
    return out
