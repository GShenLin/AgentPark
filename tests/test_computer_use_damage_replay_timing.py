"""Offline regressions for slow-startup retries and end-to-end vs per-attempt receipt timing."""
from __future__ import annotations

from pathlib import Path
import sys

from src.computer_use.fast_actor.learning.damage_replay import DamageReplay, LaunchGate
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow
from src.computer_use.realtime.resource_signal import Loss
from tests.test_computer_use_damage_replay import samples
from tests.test_computer_use_damage_replay_resilience import _pid_alive, _write_loop_worker, _write_worker


def _evidence(tag: str) -> ImpactEvidence:
    win = ResponseWindow(control='x', companion='v', earliest_ms=220, latest_ms=60, hold_ms=160)
    return ImpactEvidence(key=(tag * 32)[:32], response=win, before=0.9, after=0.8, reaction_ms=25, press_lead_ms=-20)


def test_slow_startup_retry_success_reports_first_attempt_and_end_to_end_elapsed(tmp_path: Path):
    flag = tmp_path / 'slow_once.flag'
    cmd = _write_loop_worker(
        tmp_path,
        'slow_startup_then_ok',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
        pre_ready=(
            f'flag = Path({str(flag)!r})\n'
            'if not flag.exists():\n'
            '    flag.write_text("attempt1", encoding="utf-8")\n'
            '    time.sleep(30)\n'
            'time.sleep(0.18)'
        ),
    )
    persisted: list[int] = []
    replay = DamageReplay(
        startup_timeout_s=0.45,
        request_timeout_s=5.0,
        max_attempts=2,
        worker_command=cmd,
        launch_gate=LaunchGate(interval_s=0.10),
    )
    replay.persist = lambda rows: (persisted.extend(r.frame for r in rows) or True)
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7, intervention=_evidence('a'))
        with replay.condition:
            done = replay.condition.wait_for(lambda: len(replay.jobs) == 1, timeout=replay.single_item_budget_s + 5.0)
        assert done is True, replay.stats()
        stats = replay.stats()
        assert stats['completed'] == 1 and stats['tasks'][0]['durable'] is True
        assert not replay.closed
    finally:
        replay.finish()

    assert persisted == [48]
    job = replay.stats()['jobs'][0]
    assert job['status'] == 'learned' and job['attempts'] == 2
    assert 'TimeoutError' in job['prior_error'] and 'startup' in job['prior_error']
    assert len(job['prior_attempts']) == 1
    first = job['prior_attempts'][0]
    assert first['attempt'] == 1 and first['pid'] != job['pid']
    assert first['error'] == job['prior_error']
    assert first['elapsed_ms'] >= 380
    assert job['startup_ms'] >= 150
    assert job['attempt_elapsed_ms'] >= job['startup_ms'] + job['compute_ms'] - 15
    assert job['elapsed_ms'] > job['attempt_elapsed_ms']
    assert job['elapsed_ms'] >= first['elapsed_ms'] + job['attempt_elapsed_ms'] - 25
    assert not _pid_alive(first['pid']) and not _pid_alive(job['pid'])


def test_slow_startup_exhausting_retries_fails_reliably_with_both_attempt_timings(tmp_path: Path):
    cmd = _write_worker(tmp_path, 'always_slow_startup', 'time.sleep(30)\n')
    persisted: list[int] = []
    replay = DamageReplay(
        startup_timeout_s=0.35,
        request_timeout_s=2.0,
        max_attempts=2,
        worker_command=cmd,
        launch_gate=LaunchGate(interval_s=0.10),
    )
    replay.persist = lambda rows: (persisted.extend(r.frame for r in rows) or True)
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7, intervention=_evidence('b'))
        with replay.condition:
            done = replay.condition.wait_for(lambda: len(replay.jobs) == 1, timeout=replay.single_item_budget_s + 5.0)
        assert done is True, replay.stats()
    finally:
        replay.finish()

    assert persisted == []
    stats = replay.stats()
    assert stats['accepted'] == 1 and stats['completed'] == 0
    assert stats['tasks'][0]['status'] == 'failed' and 'startup' in stats['tasks'][0]['error']
    job = stats['jobs'][0]
    assert job['status'] == 'failed' and job['attempts'] == 2
    assert 'TimeoutError' in job['error'] and 'startup' in job['error']
    assert len(job['prior_attempts']) == 1
    first = job['prior_attempts'][0]
    assert first['attempt'] == 1 and first['pid'] != job['pid']
    assert first['error'] == job['prior_error']
    assert first['elapsed_ms'] >= 280 and job['attempt_elapsed_ms'] >= 280
    assert job['elapsed_ms'] > job['attempt_elapsed_ms']
    assert job['elapsed_ms'] >= first['elapsed_ms'] + job['attempt_elapsed_ms'] - 25
    assert not _pid_alive(first['pid']) and not _pid_alive(job['pid'])


def test_single_attempt_cold_and_warm_jobs_report_consistent_timing_fields(tmp_path: Path):
    cmd = _write_loop_worker(
        tmp_path,
        'steady_timing',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
        pre_ready='time.sleep(0.12)',
    )
    replay = DamageReplay(
        startup_timeout_s=10.0,
        request_timeout_s=5.0,
        max_attempts=2,
        worker_command=cmd,
        launch_gate=LaunchGate(interval_s=0.05),
    )
    frames = list(samples())
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=_evidence('c'))
        replay.submit(Loss(53, 2120, 2160, 0.8, 0.7), frames, 7, intervention=_evidence('d'))
        replay.finish()
    finally:
        replay.finish()

    j1, j2 = replay.stats()['jobs']
    assert j1['attempts'] == 1 and 'prior_error' not in j1 and 'prior_attempts' not in j1
    assert j1['elapsed_ms'] == j1['attempt_elapsed_ms'] and j1['startup_ms'] >= 100
    assert j2['attempts'] == 1 and j2['reused'] is True and j2['startup_ms'] == 0
    assert j2['elapsed_ms'] == j2['attempt_elapsed_ms'] and j2['compute_ms'] <= j2['attempt_elapsed_ms'] + 5
