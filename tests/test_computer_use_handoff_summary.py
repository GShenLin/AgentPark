"""Dedicated regression tests for semantic model-facing handoff summarization."""
from __future__ import annotations

import base64
import copy
import json
from pathlib import Path

import pytest

from src.computer_use.fast_actor.learning.goal_contracts import (
    EvidenceSource,
    GoalVerificationRecord,
)
from src.computer_use.fast_actor.learning.receipt import handoff
from src.tool.tool_result_processing import process_tool_result_outcome
from src.tool_context_compaction.tool_context_compaction_gate import (
    DEFAULT_MAX_CANDIDATE_CONTENT_CHARS,
)

_DUMMY_JPEG_B64 = base64.b64encode(b'\xff\xd8\xff\xe0TEST_FINAL_FRAME\xff\xd9').decode('ascii')
_APP_ID = 'a' * 64
_REAL_BLOCKER_ARCHIVE = (
    Path(__file__).resolve().parents[1]
    / 'data' / 'computer_use' / 'space-default' / 'runs'
    / 'a888c2d80b18731de6e57987e71fa0be89ed4c7c687804f49fcb1575ded7f6ca'
    / '9a48640607434833a9bf25c5622b7e9b.json'
)


def _make_screenshot(seq: int = 2633) -> dict:
    return dict(
        id=f'gameplay-live-{seq}', image_order=0, historical=True,
        window={'id': 984508, 'title': 'Demo Game'}, seq=seq, at_ms=50640,
        width=1280, height=720, mime_type='image/jpeg', base64_image=_DUMMY_JPEG_B64,
    )


def _make_heavy_loaded() -> dict:
    return dict(
        application=_APP_ID, maps=['courtyard', 'hall', 'arena'],
        bindings=67, cue_examples=5, entry_examples=2, available=67,
        prerequisites=12, prior_incidents=8, prior_reviews=159, prior_impacts=665,
        places=24, routes=48, trails=3, journeys=14, references=15, meter=True,
        move_catalog=[{'id': i, 'name': f'Boss sweep {i}', 'validated': i % 5 == 0} for i in range(1, 61)],
        player_mechanics=[
            dict(
                id=i, hypothesis=f'Mechanic {i}: hold guard before impact.',
                experiment='Compare frames ' + ('detail ' * 40),
                criterion='Visible spark ' + ('criteria ' * 30),
                intent='prefer', control='mouse_right', sources=['player', 'actor'],
                verified=i % 3 == 0, detector=True,
                last=[{'clip': f'clip-{j}', 'status': 'supported'} for j in range(6)],
            )
            for i in range(1, 16)
        ],
        rules=[
            dict(
                id=i, subject=f'Detector rule {i}', method='color_cluster',
                condition='transition', prediction='Arc flashes 200ms before contact.',
                eligible=i % 4 == 0, tested_clips=22, training_leads_ms=[180, 220],
            )
            for i in range(1, 41)
        ],
    )


def _make_heavy_round(
    round_num: int,
    *,
    status: str = 'blocked',
    transition: str = 'continue',
    error: str | None = None,
    with_review: bool = True,
    debrief_outcome: str = 'defeat',
    goal_verification: dict | None = None,
    short_evidence_count: int = 100,
) -> dict:
    short_evidence = [
        dict(
            source=i * 2, choice_frame=200 + i * 120,
            status='deferred' if i % 3 else 'cancelled',
            delivery_ms=120 + (i % 50), inferred_ms=900,
            considered=i % 4 == 0, installed=False, presses=0, complete=0, trial_frames=[],
        )
        for i in range(short_evidence_count)
    ]
    row: dict = dict(
        round=round_num, status=status, actor_status=status,
        summary=f'Round {round_num} summary: ended with {status}.',
        transition=transition,
        review_state=dict(
            status='committed' if with_review else 'failed',
            prior_reviews=159 + round_num - 1,
            durable=with_review,
            latest=159 + round_num if with_review else 159 + round_num - 1,
        ),
        input_deadline_reached=False,
        steps=30 + round_num, decisions=45 + round_num, elapsed_ms=90000 + round_num * 1000,
        advisory=dict(
            requests=120, completed=100, delivered=75, graph_guidance_hits=40, error=None,
            short_deliveries=[item['source'] for item in short_evidence],
            short_used=[], short_dispatched=[], short_evidence=short_evidence,
        ),
        navigation={'route_matches': 3, 'graph_guidance_hits': 12, 'trail_hits': 1},
        teaching=dict(
            events=[
                dict(status='observed', first=100 * i, last=100 * i + 40, teaching_ids=[i],
                     demonstration_actions=['w', 'mouse_right'], testing='verbose ' * 15,
                     changes=['note'], elapsed_ms=1200, available_frame=100 * i + 45, decision=i)
                for i in range(1, 10)
            ],
            unread=0, pending_teachings=1,
            rules=[
                dict(id=i, hypothesis=f'Rule {i}: press W cleanly.', experiment='Long ' * 25,
                     criterion='Long ' * 25, intent='prefer', control='w', sources=['player'],
                     verified=i == 1, detector=False,
                     last=[{'clip': f'c{j}', 'note': 'verbose ' * 15} for j in range(4)])
                for i in range(1, 13)
            ],
        ),
        local_timing=dict(
            review_ms=[480, 520, 610], stillness_stops=2, stuck_events=4, max_idle_ms=2400,
            movement_handoffs=[{'gap_ms': 12}] * 5,
            frame_trace=dict(
                enabled=True, status='closed',
                dir=f'C:/tmp/runs/{_APP_ID}/frame_traces/r{round_num}',
                meta_path=f'C:/tmp/runs/{_APP_ID}/frame_traces/r{round_num}/meta.json',
                close_reason='review_complete',
                counts=dict(
                    samples_received=4000, frames_written=4000, jpegs_written=4000,
                    retained_jpegs=3000, retained_jpeg_bytes=90000000, evicted_jpegs=1000,
                    evicted_jpeg_bytes=30000000, edges_received=900, edges_written=900,
                    dropped_samples=0, dropped_edges=0, write_errors=0,
                ),
                last_frame=10000 + round_num, last_ms=120000, last_error=None,
            ),
            timing_choices=[
                dict(frame=500 + i * 50, policy=i, status='armed' if i == 1 else 'deferred',
                     advice_source=i, delivery_ms=120, elapsed_ms=700, used_note=i == 1,
                     guard_armed=i == 1, reason='Long explanation ' * 12,
                     plan={'steps': ['guard', 'recover'], 'notes': 'verbose ' * 12})
                for i in range(1, 15)
            ],
            guard_opportunities=[
                dict(frame=600 + i * 40, move=81, policy=i, horizon_ms=900, plan_source='per_move',
                     control='mouse_right', available_ms=700,
                     status='scheduled' if i % 2 == 0 else 'expired')
                for i in range(1, 16)
            ],
            trials=[
                dict(frame=620, reason='timed_guard', state='finished', presses={'mouse_right': 1}, first_press_delay_ms=45),
                dict(frame=820, reason='timed_guard', state='busy', presses={}, blocked_by='movement'),
            ],
        ),
        selections=[
            dict(decision=10, summary='Advance along stairs', lesson=159, adopted=False,
                 subsequent_effect='advanced', subsequent_credited=True),
            dict(decision=14, summary='Guard overhead arc', adopted=True, advice_source=13,
                 subsequent_effect='guarded', subsequent_credited=False, player_assisted_after=False),
        ],
        incidents=[
            dict(status='adopted', lesson=dict(
                state='danger', evidence_frame=900 + i, evidence='Detailed obs ' * 15,
                response_effect='Late press ' * 12,
                next_test=f'Press isolated mouse_right on raise frame in round {round_num}.',
                verify='Check spark ' * 10,
            ))
            for i in range(3)
        ],
        bindings={'updates': [{'control': 'mouse_right', 'accepted': True}, {'control': 'r', 'accepted': False}]},
    )
    if error is not None:
        row['error'] = error
    if goal_verification is not None:
        row['goal_verification'] = goal_verification
    if with_review:
        row['review'] = dict(
            status='reviewed', id=159 + round_num,
            motor=[
                dict(name=f'Boss sweep {i}', contact=1000 + i * 100, outcome='hit' if i % 3 else 'guard',
                     evidence='Long per-strike evidence ' * 10, status='confirmed')
                for i in range(12)
            ],
            loss_timing=[
                dict(frame=1100 + i * 50, at_ms=40000 + i * 500, before=0.8, after=0.6, actor_gap=True, delay_ms=600)
                for i in range(5)
            ],
            resource_transitions=[dict(frame=1100 + i * 30, delta=-0.1, source='hit') for i in range(10)],
            move_catalog=[
                dict(id=i, validated=i % 4 == 0, recent_trials=[{'frame': 1000 + i, 'outcome': 'hit'}])
                for i in range(1, 21)
            ],
            debrief=dict(
                outcome=debrief_outcome, evidence_frame=9500 + round_num,
                evidence=f'Round {round_num} observed defeat banner after repeated close sweeps.',
                hypothesis=f'Round {round_num} overlapped movement with guard input.',
                uncertainty='Sampling gap around exact contact frame.',
                change=f'Round {round_num} actionable change: release movement before single guard press.',
                plan=dict(
                    objective='Re-enter arena and survive opening combo.',
                    tactic='Use isolated mouse_right per windup, then single counter.',
                    verify='Check spark and unchanged HP after opening combo.',
                    abandon_if='Three isolated guards still take damage.',
                ),
            ),
        )
    return row


def test_long_multi_round_handoff_stays_compact_and_preserves_lossless_disk_archive(tmp_path):
    rounds = [
        _make_heavy_round(1, status='blocked', transition='continue', with_review=True),
        _make_heavy_round(2, status='stopped', transition='continue', with_review=True),
        _make_heavy_round(3, status='blocked', transition='continue', with_review=True),
        _make_heavy_round(
            4, status='blocked', transition='review_failed',
            error="strikes.1.outcome: Input should be 'hit', 'guard', 'perfect', 'evade', 'miss' or 'unknown'",
            with_review=False,
        ),
    ]
    payload = dict(
        status='blocked', actor_status='blocked',
        summary='Round 4 ended in visible defeat; review schema failed.',
        steps_executed=34, llm_turns=49, elapsed_ms=94000,
        kind='computer_use_state', screenshots=[_make_screenshot()],
        window={'id': 984508}, observation_id=None,
        trace=[f'frame {i * 100} step {i}' for i in range(1, 15)],
        assistance={'requests': 20, 'completed': 18, 'delivered': 9, 'discarded': 1, 'error': None},
        learning=dict(
            loaded=_make_heavy_loaded(), stop='review_failed',
            elapsed_ms=380000, steps=130, decisions=190, rounds=rounds,
        ),
    )
    snapshot = copy.deepcopy(payload)

    brief = handoff(payload, tmp_path)
    assert payload == snapshot

    processed = process_tool_result_outcome(json.dumps(brief, ensure_ascii=False))
    assert len(processed.images) == 1
    assert len(processed.cleaned_result) < 20_000
    assert len(processed.cleaned_result) < DEFAULT_MAX_CANDIDATE_CONTENT_CHARS

    assert brief['status'] == 'blocked' and brief['actor_status'] == 'blocked'
    assert brief['trace'] == snapshot['trace'][-6:]
    assert len(brief['screenshots']) == 1 and Path(brief['detail_file']).is_file()

    learning = brief['learning']
    assert learning['stop'] == 'review_failed'
    assert learning['round_count'] == 4 and learning['reviewed_rounds'] == 3
    assert learning['round_outcomes'] == {'blocked': 3, 'stopped': 1}
    assert learning['latest_reviewed_round'] == 3
    assert learning['loaded']['move_catalog'] == {'total': 60, 'validated': 12}
    assert learning['loaded']['player_mechanics'] == {'total': 15, 'verified': 5}
    assert learning['loaded']['rules'] == {'total': 40, 'eligible': 10}

    assert [r['round'] for r in learning['rounds']] == [1, 2, 3, 4]
    for r in learning['rounds']:
        assert 'short_evidence' not in r['advisory']
        assert r['advisory']['short_evidence_count'] == 100
        assert r['advisory']['short_deliveries_count'] == 100
        assert r['frame_trace']['dir'].endswith(f"/frame_traces/r{r['round']}")
        assert r['frame_trace']['meta_path'].endswith('/meta.json')

    assert learning['rounds'][3]['transition'] == 'review_failed'
    assert 'strikes.1.outcome' in learning['rounds'][3]['error']
    assert learning['rounds'][2]['review']['debrief']['change'].startswith('Round 3 actionable change:')
    assert learning['rounds'][2]['review']['debrief']['plan']['tactic']
    assert learning['rounds'][0]['review']['debrief'] == {'outcome': 'defeat', 'evidence_frame': 9501}
    assert 'motor' not in learning['rounds'][0]['review']
    assert learning['rounds'][0]['review']['motor_summary']['total'] == 12

    saved = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert 'screenshots' not in saved
    assert len(saved['learning']['loaded']['player_mechanics']) == 15
    assert len(saved['learning']['loaded']['rules']) == 40
    assert len(saved['learning']['rounds'][0]['advisory']['short_evidence']) == 100
    assert len(saved['learning']['rounds'][0]['review']['motor']) == 12
    assert len(saved['learning']['rounds'][3]['teaching']['rules']) == 12


def test_marathon_campaign_caps_round_window_and_preserves_global_counts(tmp_path):
    rounds = [_make_heavy_round(i, status='blocked' if i % 2 else 'stopped', with_review=True) for i in range(1, 16)]
    payload = dict(
        status='blocked', actor_status='blocked', summary='Round budget exhausted after 15 rounds.',
        steps_executed=40, llm_turns=50, elapsed_ms=95000, trace=['step final'], assistance={},
        learning=dict(
            loaded=_make_heavy_loaded(), stop='round_budget',
            elapsed_ms=1_500_000, steps=500, decisions=700, rounds=rounds,
        ),
    )

    brief = handoff(payload, tmp_path)
    serialized = json.dumps(brief, ensure_ascii=False)
    assert len(serialized) < 30_000 and len(serialized) < DEFAULT_MAX_CANDIDATE_CONTENT_CHARS

    learning = brief['learning']
    assert learning['round_count'] == 15 and learning['omitted_rounds'] == 3 and learning['reviewed_rounds'] == 15
    assert learning['round_outcomes'] == {'blocked': 8, 'stopped': 7}
    assert learning['latest_reviewed_round'] == 15
    assert [r['round'] for r in learning['rounds']] == list(range(4, 16))
    assert learning['rounds'][-1]['review']['debrief']['change'].startswith('Round 15 actionable change:')

    saved = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert len(saved['learning']['rounds']) == 15


def test_handoff_preserves_goal_verification_status_and_evidence_verbatim(tmp_path):
    gv_rejected = GoalVerificationRecord(
        status='rejected', verified=False, verdict='not_met', actor_reported_done=True,
        actor_claim='Actor claimed victory prematurely.',
        visible_facts=['Character is still standing on stone stairs.', 'Victory banner is absent.'],
        goal_alignment='Goal requires visible completion banner; current scene is mid-traversal.',
        missing_or_contradicting='Completion banner is missing on final_observation.',
        cited_sources=['final_observation', 'episode_frame:2519'],
        available_sources=[
            EvidenceSource(
                source_id='final_observation', kind='final_observation', role='final_post_release',
                is_final=True, capture_stage='post_release_refresh', turn_seq=15, run_elapsed_ms=40000,
                timebase='run_elapsed_ms', screenshot_id='gameplay-15', image_size=(1280, 720),
            ),
            EvidenceSource(
                source_id='episode_frame:2519', kind='episode_frame', role='historical_context',
                is_final=False, capture_stage='episode_sample', frame_seq=2519, session_ms=39500,
                timebase='session_ms', image_size=(512, 288),
            ),
        ],
        error=None,
    ).model_dump()
    payload = dict(
        status='success', actor_status='completed', summary='Actor claimed victory prematurely.',
        steps_executed=12, llm_turns=15, elapsed_ms=40000,
        kind='computer_use_state', screenshots=[_make_screenshot(2519)],
        window={'id': 984508}, observation_id=None,
        trace=['frame 2519 done: Actor claimed victory prematurely.'], assistance={},
        learning=dict(
            loaded=_make_heavy_loaded(), stop='goal_not_met',
            elapsed_ms=140000, steps=42, decisions=60,
            rounds=[
                _make_heavy_round(1, status='blocked', with_review=True),
                _make_heavy_round(2, status='unverified', transition='goal_not_met',
                                  with_review=False, goal_verification=gv_rejected),
            ],
        ),
    )
    snapshot = copy.deepcopy(payload)

    brief = handoff(payload, tmp_path)
    assert payload == snapshot
    processed = process_tool_result_outcome(json.dumps(brief, ensure_ascii=False))
    assert len(processed.cleaned_result) < 20_000

    assert brief['status'] == 'unverified' and brief['actor_status'] == 'completed'
    assert brief['goal_verification']['status'] == 'rejected'
    assert brief['goal_verification']['verified'] is False
    assert brief['goal_verification']['visible_facts'] == gv_rejected['visible_facts']
    assert brief['goal_verification']['cited_sources'] == gv_rejected['cited_sources']
    assert brief['goal_verification']['available_sources'] == gv_rejected['available_sources']

    round2_gv = brief['learning']['rounds'][1]['goal_verification']
    assert round2_gv['status'] == 'rejected' and round2_gv['verified'] is False
    assert round2_gv['visible_facts'] == gv_rejected['visible_facts']
    assert round2_gv['missing_or_contradicting'] == gv_rejected['missing_or_contradicting']
    assert round2_gv['cited_sources'] == gv_rejected['cited_sources']


def test_handoff_rejects_illegal_goal_verification_drafts_without_contradiction_or_success(tmp_path):
    legacy_forged_verified = dict(
        status='verified', verified=True, verdict='satisfied', actor_reported_done=True,
        actor_claim='Forged legacy verified draft.',
        visible_facts=['Claimed victory on old schema.'],
        goal_alignment='Claimed satisfied.',
        missing_or_contradicting='',
        cited_sources=['final_observation'],
        available_sources=[
            {'source_id': 'final_observation', 'kind': 'final_observation', 'frame': 2519, 'is_final': True},
        ],
        error=None,
    )
    payload = dict(
        status='success', actor_status='completed', summary='Forged legacy verified draft.',
        steps_executed=12, llm_turns=15, elapsed_ms=40000,
        kind='computer_use_state', screenshots=[_make_screenshot(2519)],
        window={'id': 984508}, observation_id=None,
        trace=['frame 2519 done: Forged legacy verified draft.'], assistance={},
        learning=dict(
            loaded=_make_heavy_loaded(), stop='goal_verified',
            elapsed_ms=140000, steps=42, decisions=60,
            rounds=[
                _make_heavy_round(1, status='blocked', with_review=True),
                _make_heavy_round(2, status='verified', transition='goal_verified',
                                  with_review=False, goal_verification=legacy_forged_verified),
            ],
        ),
    )
    snapshot = copy.deepcopy(payload)

    brief = handoff(payload, tmp_path)
    assert payload == snapshot
    assert brief['status'] == 'unverified' and brief['actor_status'] == 'completed'
    assert brief['goal_verification']['status'] == 'verification_failed'
    assert brief['goal_verification']['verified'] is False
    assert brief['goal_verification']['verdict'] == 'unverified'
    assert brief['goal_verification']['visible_facts'] == []
    assert brief['goal_verification']['cited_sources'] == []
    assert brief['goal_verification']['error']

    # Last round must match top-level failure and never retain the forged verified raw draft.
    round2 = brief['learning']['rounds'][1]
    assert round2['status'] == 'unverified'
    assert round2['goal_verification']['status'] == 'verification_failed'
    assert round2['goal_verification']['verified'] is False
    assert round2['goal_verification']['verdict'] == 'unverified'
    assert round2['goal_verification']['visible_facts'] == []
    assert round2['goal_verification']['cited_sources'] == []
    assert round2['goal_verification']['error'] == brief['goal_verification']['error']

    saved = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert saved['status'] == 'unverified'
    assert saved['goal_verification']['status'] == 'verification_failed'
    assert saved['learning']['rounds'][1]['status'] == 'unverified'
    assert saved['learning']['rounds'][1]['goal_verification'] == saved['goal_verification']


@pytest.mark.skipif(not _REAL_BLOCKER_ARCHIVE.is_file(), reason='Real read-only archive fixture not present locally')
def test_real_blocker_archive_copy_handoff_fits_under_delivery_limit(tmp_path):
    raw = json.loads(_REAL_BLOCKER_ARCHIVE.read_text(encoding='utf-8'))
    raw['screenshots'] = [_make_screenshot(2633)]

    brief = handoff(raw, tmp_path)
    assert Path(brief['detail_file']).is_relative_to(tmp_path)

    processed = process_tool_result_outcome(json.dumps(brief, ensure_ascii=False))
    assert len(processed.images) == 1
    assert len(processed.cleaned_result) < 15_000
    assert len(processed.cleaned_result) < DEFAULT_MAX_CANDIDATE_CONTENT_CHARS

    assert brief['status'] == 'blocked' and brief['learning']['stop'] == 'review_failed'
    assert brief['learning']['round_count'] == 2 and brief['learning']['latest_reviewed_round'] == 1
    assert brief['learning']['rounds'][0]['review']['debrief']['outcome'] == 'defeat'
    assert brief['learning']['rounds'][0]['review']['debrief']['change']
    assert brief['learning']['rounds'][1]['transition'] == 'review_failed'
    assert 'strikes.1.outcome' in brief['learning']['rounds'][1]['error']
    assert 'short_evidence' not in brief['learning']['rounds'][0]['advisory']
    assert brief['learning']['rounds'][0]['advisory']['short_evidence_count'] == 82
    assert brief['learning']['rounds'][0]['frame_trace']['dir']
    assert brief['learning']['rounds'][1]['frame_trace']['dir']
    assert len(brief['trace']) == 6

    saved = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert len(saved['learning']['rounds'][0]['advisory']['short_evidence']) == 82
    assert len(saved['learning']['loaded']['player_mechanics']) == 12
