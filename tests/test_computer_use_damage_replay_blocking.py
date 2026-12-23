"""Watchdog-guarded offline regressions for blocked stdin writes and blocked synchronous persist."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

from src.computer_use.fast_actor.learning.damage_replay import DamageReplay, LaunchGate
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow
from src.computer_use.realtime.resource_signal import Loss
from tests.test_computer_use_damage_replay import samples
from tests.test_computer_use_damage_replay_resilience import _pid_alive, _write_loop_worker

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _evidence(tag: str) -> ImpactEvidence:
    win = ResponseWindow(control='x', companion='v', earliest_ms=220, latest_ms=60, hold_ms=160)
    return ImpactEvidence(key=(tag * 32)[:32], response=win, before=0.9, after=0.8, reaction_ms=25, press_lead_ms=-20)


def _run_with_watchdog(script: str, *, timeout_s: float = 15.0) -> dict:
    """Execute a blocking-IPC scenario inside an independent OS-watchdog child process."""
    env = dict(os.environ, PYTHONPATH=str(_REPO_ROOT))
    proc = subprocess.run(
        [sys.executable, '-B', '-c', script],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    assert proc.returncode == 0, f'rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}'
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_watchdog_ready_worker_never_reading_stdin_times_out_within_request_budget():
    script = """
import json, sys, time
from tests.test_computer_use_damage_replay import DamageReplay, Loss, samples
from src.computer_use.fast_actor.learning.damage_replay import LaunchGate
from tests.test_computer_use_damage_replay_resilience import _pid_alive

cmd = [sys.executable, '-I', '-c',
       'import time\\nprint(\\'{"protocol":1,"type":"ready"}\\', flush=True)\\ntime.sleep(60)\\n']
r = DamageReplay(worker_command=cmd, request_timeout_s=0.25, max_attempts=1,
                 launch_gate=LaunchGate(interval_s=0.05))
r.submit(Loss(55, 2200, 2240, 0.8, 0.7), list(samples()), 7)
for _ in range(1000):
    if r._worker and r._worker.ready:
        break
    time.sleep(0.01)
assert r._worker and r._worker.ready
time.sleep(0.1)
t0 = time.monotonic()
ok = r.finish(0.3)
elapsed = time.monotonic() - t0
stats = r.stats()
pid = stats['jobs'][0]['pid']
print(json.dumps({
    'ok': ok,
    'elapsed': round(elapsed, 3),
    'thread_alive': bool(r.thread and r.thread.is_alive()),
    'pid_alive': _pid_alive(pid),
    'stats': stats,
}))
"""
    out = _run_with_watchdog(script, timeout_s=15.0)
    assert out['ok'] is True
    assert out['elapsed'] < 2.0, out
    assert not out['thread_alive'] and not out['pid_alive']
    stats = out['stats']
    assert stats['accepted'] == 1 and stats['completed'] == 0
    assert stats['tasks'][0]['status'] == 'failed'
    assert 'TimeoutError' in stats['jobs'][0]['error'] and 'study' in stats['jobs'][0]['error']


def test_watchdog_finish_interrupts_blocked_stdin_write_before_long_request_timeout():
    script = """
import json, sys, time
from tests.test_computer_use_damage_replay import DamageReplay, Loss, samples
from src.computer_use.fast_actor.learning.damage_replay import LaunchGate
from tests.test_computer_use_damage_replay_resilience import _pid_alive

cmd = [sys.executable, '-I', '-c',
       'import time\\nprint(\\'{"protocol":1,"type":"ready"}\\', flush=True)\\ntime.sleep(60)\\n']
r = DamageReplay(worker_command=cmd, request_timeout_s=15.0, max_attempts=2,
                 launch_gate=LaunchGate(interval_s=0.05))
frames = list(samples())
r.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7)
r.submit(Loss(49, 1960, 2000, 0.8, 0.7), frames, 7)
for _ in range(1000):
    if r._worker and r._worker.ready:
        break
    time.sleep(0.01)
assert r._worker and r._worker.ready
pid = r._worker.pid
time.sleep(0.05)
t0 = time.monotonic()
ok = r.finish(0.3)
elapsed = time.monotonic() - t0
print(json.dumps({
    'ok': ok,
    'elapsed': round(elapsed, 3),
    'thread_alive': bool(r.thread and r.thread.is_alive()),
    'pid_alive': _pid_alive(pid),
    'stats': r.stats(),
}))
"""
    out = _run_with_watchdog(script, timeout_s=15.0)
    assert out['ok'] is True
    assert out['elapsed'] < 2.5, out
    assert not out['thread_alive'] and not out['pid_alive']
    stats = out['stats']
    assert stats['accepted'] == 2 and stats['completed'] == 0
    assert all(t['status'] == 'failed' and 'shutdown deadline' in t['error'] for t in stats['tasks'])


def test_blocked_stdin_write_recovers_on_retry_without_duplicate_writes_or_neighbor_loss(tmp_path: Path):
    flag = tmp_path / 'unread_once.flag'
    cmd = _write_loop_worker(
        tmp_path,
        'unread_once',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})\n'
        f'flag = Path({str(flag)!r})\n'
        'if ev["frame"] == 48 and not flag.exists():\n'
        '    flag.write_text("wedged_after_48", encoding="utf-8")\n'
        '    time.sleep(60)',
    )
    frames = list(samples())
    persisted: list[int] = []
    replay = DamageReplay(
        startup_timeout_s=15.0,
        request_timeout_s=0.45,
        max_attempts=2,
        worker_command=cmd,
        launch_gate=LaunchGate(interval_s=0.05),
    )
    replay.persist = lambda rows: (persisted.extend(r.frame for r in rows) or True)
    try:
        for n in (48, 49, 53):
            replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7, intervention=_evidence(f'{n:x}'))
        assert replay.finish(10.0) is True
    finally:
        replay.finish(5.0)

    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 3, stats
    assert persisted == [48, 49, 53]
    j48, j49, j53 = stats['jobs']
    assert j48['attempts'] == 1 and j49['attempts'] == 2 and j53['attempts'] == 1
    assert 'TimeoutError' in j49['prior_error'] and j49['elapsed_ms'] > j49['attempt_elapsed_ms']
    assert j48['pid'] != j49['pid'] and j49['pid'] == j53['pid'] and j53['reused'] is True
    assert not _pid_alive(j48['pid']) and not _pid_alive(j49['pid'])
    assert replay.thread and not replay.thread.is_alive()


def test_blocked_synchronous_persist_bounds_finish_without_fake_success_or_retry(tmp_path: Path):
    cmd = _write_loop_worker(
        tmp_path,
        'fast_worker',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
    )
    frames = list(samples())

    # Case A: persist blocks past finish(timeout), then eventually succeeds without duplication.
    entered_a = Event()
    release_a = Event()
    calls_a: list[int] = []

    def blocking_ok_persist(rows):
        calls_a.append(rows[0].frame)
        entered_a.set()
        assert release_a.wait(timeout=10.0)
        return True

    r_ok = DamageReplay(
        startup_timeout_s=15.0, request_timeout_s=5.0, max_attempts=2,
        worker_command=cmd, launch_gate=LaunchGate(interval_s=0.05),
    )
    r_ok.persist = blocking_ok_persist
    try:
        r_ok.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=_evidence('a'))
        r_ok.submit(Loss(49, 1960, 2000, 0.8, 0.7), frames, 7, intervention=_evidence('b'))
        assert entered_a.wait(timeout=10.0)
        worker_pid = r_ok.tasks[48]['pid']
        t0 = monotonic()
        finished = r_ok.finish(0.25)
        elapsed = monotonic() - t0
        assert finished is False and elapsed < 1.5
        assert not _pid_alive(worker_pid)
        mid = r_ok.stats()
        assert mid['completed'] == 0
        assert mid['shutdown_timed_out'] is True and mid['shutdown_incomplete'] is True
        assert mid['persisting_frame'] == 48
        by_frame = {t['frame']: t for t in mid['tasks']}
        assert by_frame[48]['status'] == 'persisting'
        assert by_frame[49]['status'] == 'failed' and 'persist remained blocked' in by_frame[49]['error']
        release_a.set()
        assert r_ok.finish(5.0) is True
        after = r_ok.stats()
        assert after['completed'] == 1 and calls_a == [48]
        assert after['shutdown_timed_out'] is True and after['shutdown_incomplete'] is False
        assert {t['frame']: t['status'] for t in after['tasks']} == {48: 'learned', 49: 'failed'}
    finally:
        release_a.set()
        r_ok.finish(5.0)

    # Case B: persist blocks past finish(timeout), then raises OSError -> fails once with zero retries.
    entered_b = Event()
    release_b = Event()
    calls_b: list[int] = []

    def blocking_fail_persist(rows):
        calls_b.append(rows[0].frame)
        entered_b.set()
        assert release_b.wait(timeout=10.0)
        raise OSError('disk stalled')

    r_fail = DamageReplay(
        startup_timeout_s=15.0, request_timeout_s=5.0, max_attempts=2,
        worker_command=cmd, launch_gate=LaunchGate(interval_s=0.05),
    )
    r_fail.persist = blocking_fail_persist
    try:
        r_fail.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=_evidence('c'))
        assert entered_b.wait(timeout=10.0)
        t0 = monotonic()
        assert r_fail.finish(0.25) is False and (monotonic() - t0) < 1.5
        release_b.set()
        assert r_fail.finish(5.0) is True
        stats = r_fail.stats()
        assert stats['completed'] == 0 and calls_b == [48]
        assert stats['jobs'][0]['attempts'] == 1 and 'disk stalled' in stats['jobs'][0]['error']
        assert stats['tasks'][0]['status'] == 'failed'
    finally:
        release_b.set()
        r_fail.finish(5.0)
