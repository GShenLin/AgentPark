"""Deterministic offline tests for DamageReplay worker reuse, stalls, failures, and bounded shutdown."""
from __future__ import annotations

import os
from pathlib import Path
import sys
from textwrap import indent
from time import monotonic, sleep

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.damage_replay import DamageReplay, LaunchGate
from src.computer_use.fast_actor.learning.impact_store import parse_impact_lines
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow
from src.computer_use.realtime.replay_kernel import study as kernel_study
from src.computer_use.realtime.resource_signal import Loss
from tests.test_computer_use_damage_replay import samples


def _win_query_process(pid: int, query):
    import ctypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        return query(ctypes, k32, handle)
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    if os.name == 'nt':
        def _alive(ctypes, k32, handle):
            k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
        return bool(_win_query_process(pid, _alive))
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _win_priority_class(pid: int) -> int | None:
    if os.name != 'nt':
        return None
    def _prio(ctypes, k32, handle):
        k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        k32.GetPriorityClass.restype = ctypes.c_uint32
        return int(k32.GetPriorityClass(handle))
    return _win_query_process(pid, _prio)


def _evidence(tag: str) -> ImpactEvidence:
    win = ResponseWindow(control='x', companion='v', earliest_ms=220, latest_ms=60, hold_ms=160)
    return ImpactEvidence(key=(tag * 32)[:32], response=win, before=0.9, after=0.8, reaction_ms=25, press_lead_ms=-20)


_WORKER_PREAMBLE = """\
import json, sys, time
from pathlib import Path
def send(obj):
    sys.stdout.buffer.write((json.dumps(obj, separators=(",", ":")) + "\\n").encode("utf-8"))
    sys.stdout.buffer.flush()
def ok_study(event):
    return {
        "frame": event["frame"], "at_ms": event["at_ms"], "tested": 4, "passes": 8, "candidates": [],
        "timing": {
            "evidence": event["intervention"], "finding": "late", "next_test": "require_visual_cue",
            "target_lead_ms": None, "anchor_frame": None, "observed_horizon_ms": None, "after_anchor_ms": None,
        },
    }
"""


def _write_worker(tmp_path: Path, name: str, body: str) -> list[str]:
    script = tmp_path / f'{name}.py'
    script.write_text(_WORKER_PREAMBLE + body, encoding='utf-8')
    return [sys.executable, '-I', str(script)]


def _write_loop_worker(tmp_path: Path, name: str, on_study: str, *, pre_ready: str = '') -> list[str]:
    body = (
        f'{pre_ready}\n'
        'send({"protocol": 1, "type": "ready"})\n'
        'while True:\n'
        '    raw = sys.stdin.buffer.readline()\n'
        '    if not raw:\n'
        '        break\n'
        '    msg = json.loads(raw.decode("utf-8"))\n'
        '    if msg.get("type") == "shutdown":\n'
        '        break\n'
        '    ev = msg["event"]\n'
        f'{indent(on_study, "    ")}\n'
    )
    return _write_worker(tmp_path, name, body)


def _mk_replay(cmd, **kw) -> DamageReplay:
    defaults = dict(startup_timeout_s=15.0, request_timeout_s=5.0, max_attempts=2,
                    worker_command=cmd, launch_gate=LaunchGate(interval_s=0.05))
    defaults.update(kw)
    return DamageReplay(**defaults)


def test_slow_startup_within_startup_budget_succeeds_and_reuses_warm_worker(tmp_path):
    cmd = _write_loop_worker(
        tmp_path, 'slow_start',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
        pre_ready='time.sleep(0.90)',
    )
    frames = list(samples())
    replay = _mk_replay(cmd, request_timeout_s=0.60, max_attempts=1)
    persisted: list[list[int]] = []
    replay.persist = lambda rows: (persisted.append([r.frame for r in rows]) or True)
    try:
        for n in (48, 49, 53):
            replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7, intervention=_evidence(f'{n:x}'))
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 3, stats
    assert persisted == [[48], [49], [53]]
    jobs = stats['jobs']
    assert len(jobs) == 3 and len({j['pid'] for j in jobs}) == 1
    assert jobs[0]['reused'] is False and jobs[0]['startup_ms'] >= 800
    assert all(j['reused'] is True and j['startup_ms'] == 0 for j in jobs[1:])
    assert [s.timing.evidence.key for s in replay.snapshot()] == [_evidence(f'{n:x}').key for n in (48, 49, 53)]
    assert not _pid_alive(jobs[0]['pid'])


def test_continuous_submissions_persist_immediately_per_hit_without_duplicates_or_blocking_submit(tmp_path):
    cmd = _write_loop_worker(
        tmp_path, 'steady_worker',
        'time.sleep(0.03)\n'
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
    )
    archive = Archive(tmp_path / 'profile.json', 'a' * 64)
    persisted_batches: list[list[str]] = []

    def tracked_persist(rows):
        persisted_batches.append([r.timing.evidence.key for r in rows])
        return archive.record_impacts(rows)

    frames = list(samples())
    replay = _mk_replay(cmd)
    replay.persist = tracked_persist
    try:
        ev1, ev2, ev3, ev4 = _evidence('1'), _evidence('2'), _evidence('3'), _evidence('4')
        t0 = monotonic()
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=ev1)
        assert (monotonic() - t0) < 0.25
        with replay.condition:
            assert replay.condition.wait_for(lambda: len(replay.results) == 1, timeout=15.0)
        assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 1 and not replay.closed

        t1 = monotonic()
        replay.submit(Loss(49, 1960, 2000, 0.8, 0.7), frames, 7, intervention=ev2)
        replay.submit(Loss(49, 1960, 2000, 0.8, 0.7), frames, 7, intervention=ev2)
        replay.submit(Loss(50, 2000, 2040, 0.7, 0.6, decline_from=1960), frames, 7)
        replay.submit(Loss(53, 2120, 2160, 0.7, 0.6), frames, 7, intervention=ev3)
        replay.submit(Loss(55, 2200, 2240, 0.6, 0.5), frames, 7, intervention=ev4)
        assert (monotonic() - t1) < 0.25
        replay.finish()
        replay.submit(Loss(56, 2240, 2280, 0.5, 0.4), frames, 7, intervention=_evidence('5'))
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 4 and stats['cumulative_declines'] == 1
    assert persisted_batches == [[ev1.key], [ev2.key], [ev3.key], [ev4.key]]
    stored = parse_impact_lines(archive.impacts_path.read_bytes())
    assert [s.timing.evidence.key for s in stored] == [ev1.key, ev2.key, ev3.key, ev4.key]
    assert len({j['pid'] for j in stats['jobs']}) == 1


def test_transient_mid_request_stall_recovers_without_dropping_neighbors_or_duplicate_writes(tmp_path):
    state_file = tmp_path / 'stall_once.flag'
    cmd = _write_loop_worker(
        tmp_path, 'stall_once',
        f'flag = Path({str(state_file)!r})\n'
        'if ev["frame"] == 49 and not flag.exists():\n'
        '    flag.write_text("stalled", encoding="utf-8")\n'
        '    time.sleep(30)\n'
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
    )
    frames = list(samples())
    persisted: list[int] = []
    replay = _mk_replay(cmd, request_timeout_s=0.80)
    replay.persist = lambda rows: (persisted.extend(r.frame for r in rows) or True)
    try:
        for n in (48, 49, 53):
            replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7, intervention=_evidence(f'{n:x}'))
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 3 and persisted == [48, 49, 53]
    j48, j49, j53 = stats['jobs']
    assert j48['attempts'] == 1 and j49['attempts'] == 2 and j53['attempts'] == 1
    assert 'TimeoutError' in j49['prior_error']
    assert j48['pid'] != j49['pid'] and j49['pid'] == j53['pid'] and j53['reused'] is True
    assert not _pid_alive(j48['pid']) and not _pid_alive(j49['pid'])


def test_idle_worker_exit_between_hits_restarts_cleanly(tmp_path):
    cmd = _write_worker(
        tmp_path, 'exit_after_one',
        'send({"protocol": 1, "type": "ready"})\n'
        'raw = sys.stdin.buffer.readline()\n'
        'if raw:\n'
        '    msg = json.loads(raw.decode("utf-8"))\n'
        '    if msg.get("type") == "study":\n'
        '        send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(msg["event"])})\n',
    )
    frames = list(samples())
    replay = _mk_replay(cmd)
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=_evidence('a'))
        with replay.condition:
            assert replay.condition.wait_for(lambda: len(replay.jobs) == 1, timeout=15.0)
        sleep(0.1)
        replay.submit(Loss(49, 1960, 2000, 0.8, 0.7), frames, 7, intervention=_evidence('b'))
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 2
    assert stats['jobs'][0]['pid'] != stats['jobs'][1]['pid']
    assert [s.timing.evidence.key for s in replay.snapshot()] == [_evidence('a').key, _evidence('b').key]


def test_permanent_hang_fails_reliably_and_isolates_adjacent_hits(tmp_path):
    cmd = _write_loop_worker(
        tmp_path, 'hang_49',
        'if ev["frame"] == 49:\n'
        '    time.sleep(30)\n'
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
    )
    frames = list(samples())
    persisted: list[int] = []
    replay = _mk_replay(cmd, request_timeout_s=0.60)
    replay.persist = lambda rows: (persisted.extend(r.frame for r in rows) or True)
    try:
        for n in (48, 49, 53):
            replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7)
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == 3 and stats['completed'] == 2 and persisted == [48, 53]
    by_frame = {t['frame']: t for t in stats['tasks']}
    assert by_frame[48]['status'] == 'learned' and by_frame[53]['status'] == 'learned'
    assert by_frame[49]['status'] == 'failed' and 'TimeoutError' in by_frame[49]['error']
    assert next(j for j in stats['jobs'] if j['frames'] == [49])['attempts'] == 2
    assert all(not _pid_alive(j['pid']) for j in stats['jobs'] if 'pid' in j)


def test_study_error_protocol_fault_identity_mismatch_and_persist_failure_fail_without_retry(tmp_path):
    cmd = _write_loop_worker(
        tmp_path, 'faulty_outcomes',
        'if ev["frame"] == 48:\n'
        '    send({"protocol": 1, "type": "result", "id": msg["id"], "ok": False, "error": "ValueError: bad input"})\n'
        'elif ev["frame"] == 49:\n'
        '    bad = ok_study(ev)\n'
        '    bad["frame"] = 9999\n'
        '    send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": bad})\n'
        'elif ev["frame"] == 51:\n'
        '    sys.stdout.buffer.write(b"not-json\\n")\n'
        '    sys.stdout.buffer.flush()\n'
        'else:\n'
        '    send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
    )
    frames = list(samples())
    persist_calls: list[int] = []

    def flaky_persist(rows):
        frame = rows[0].frame
        persist_calls.append(frame)
        if frame == 53:
            raise OSError('disk full')
        return True

    replay = _mk_replay(cmd)
    replay.persist = flaky_persist
    try:
        for n in (48, 49, 51, 53, 55):
            replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7)
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['accepted'] == 5 and stats['completed'] == 1
    assert [s.frame for s in replay.snapshot()] == [55]
    assert persist_calls == [53, 55]
    by_job = {j['frames'][0]: j for j in stats['jobs']}
    assert by_job[48]['attempts'] == 1 and 'bad input' in by_job[48]['error']
    assert by_job[49]['pid'] == by_job[48]['pid'] and by_job[49]['attempts'] == 1
    assert 'contact identities' in by_job[49]['error']
    assert by_job[51]['pid'] != by_job[49]['pid'] and by_job[51]['attempts'] == 1
    assert 'Invalid replay worker JSON' in by_job[51]['error']
    assert by_job[53]['pid'] != by_job[51]['pid'] and by_job[53]['attempts'] == 1 and 'disk full' in by_job[53]['error']
    assert by_job[55]['pid'] == by_job[53]['pid'] and by_job[55]['reused'] is True


def test_respawn_respects_launch_gate_interval(tmp_path):
    flag = tmp_path / 'crash_once.flag'
    cmd = _write_loop_worker(
        tmp_path, 'crash_once',
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(ev)})',
        pre_ready=(
            f'flag = Path({str(flag)!r})\n'
            'if not flag.exists():\n'
            '    flag.write_text("crashed", encoding="utf-8")\n'
            '    sys.stderr.write("transient boom\\n")\n'
            '    sys.stderr.flush()\n'
            '    raise SystemExit(1)'
        ),
    )
    t0 = monotonic()
    replay = _mk_replay(cmd, launch_gate=LaunchGate(interval_s=1.0))
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7)
        replay.finish()
    finally:
        replay.finish()

    stats = replay.stats()
    assert stats['completed'] == 1 and stats['jobs'][0]['attempts'] == 2
    assert 'transient boom' in stats['jobs'][0]['prior_error']
    assert (monotonic() - t0) >= 0.95


def test_finish_enforces_bounded_deadline_on_wedged_startup_and_kills_worker(tmp_path):
    cmd = _write_worker(tmp_path, 'wedged_startup', 'time.sleep(60)\n')
    replay = _mk_replay(cmd, request_timeout_s=15.0, close_timeout_s=0.4)
    frames = list(samples())
    for n in (48, 49, 53):
        replay.submit(Loss(n, n * 40, n * 40 + 40, 0.9, 0.8), frames, 7)
    with replay.condition:
        assert replay.condition.wait_for(lambda: replay.tasks[48]['status'] == 'processing', timeout=15.0)
    wedged_pid = replay.tasks[48]['pid']
    t0 = monotonic()
    replay.finish()
    assert (monotonic() - t0) < 4.0
    assert replay.thread and not replay.thread.is_alive() and not _pid_alive(wedged_pid)
    stats = replay.stats()
    assert stats['accepted'] == 3 and stats['completed'] == 0
    assert all(t['status'] == 'failed' and 'shutdown deadline' in t['error'] for t in stats['tasks'])


def test_finish_force_kills_worker_that_ignores_shutdown(tmp_path):
    cmd = _write_worker(
        tmp_path, 'ignore_shutdown',
        'send({"protocol": 1, "type": "ready"})\n'
        'msg = json.loads(sys.stdin.buffer.readline().decode("utf-8"))\n'
        'send({"protocol": 1, "type": "result", "id": msg["id"], "ok": True, "study": ok_study(msg["event"])})\n'
        'time.sleep(60)\n',
    )
    replay = _mk_replay(cmd, shutdown_timeout_s=0.25, close_timeout_s=10.0)
    replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7)
    with replay.condition:
        assert replay.condition.wait_for(lambda: len(replay.results) == 1, timeout=15.0)
    worker_pid = replay.stats()['jobs'][0]['pid']
    t0 = monotonic()
    replay.finish()
    assert (monotonic() - t0) < 4.0 and replay.stats()['completed'] == 1
    assert not _pid_alive(worker_pid) and replay.thread and not replay.thread.is_alive()


def test_finish_without_submissions_is_immediate():
    replay = DamageReplay()
    t0 = monotonic()
    replay.finish()
    assert (monotonic() - t0) < 0.05 and replay.closed and replay.thread is None
    replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7)
    assert replay.stats()['accepted'] == 0 and replay.thread is None


def test_real_replay_kernel_matches_in_process_study_across_multiple_hits(tmp_path):
    archive = Archive(tmp_path / 'profile.json', 'c' * 64)
    frames = list(samples())
    ev1, ev2 = _evidence('d'), _evidence('e')
    replay = DamageReplay(launch_gate=LaunchGate(interval_s=0.05))
    replay.persist = archive.record_impacts
    worker_prio = None
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7, intervention=ev1)
        with replay.condition:
            assert replay.condition.wait_for(lambda: len(replay.jobs) == 1, timeout=15.0)
        worker_prio = _win_priority_class(replay.stats()['jobs'][0]['pid'])
        replay.submit(Loss(53, 2120, 2160, 0.8, 0.7), frames, 7, intervention=ev2)
        replay.finish()
    finally:
        replay.finish()

    if os.name == 'nt':
        assert worker_prio == 0x00004000
    results = replay.snapshot()
    assert len(results) == 2 and len({j['pid'] for j in replay.stats()['jobs']}) == 1
    for loss, ev, actual in ((Loss(48, 1920, 1960, 0.9, 0.8), ev1, results[0]),
                             (Loss(53, 2120, 2160, 0.8, 0.7), ev2, results[1])):
        expected = kernel_study(dict(
            frame=loss.frame, at_ms=loss.at_ms, intervention=ev.model_dump(),
            samples=[[s.ms, s.frame, [[sub.number, sub.views.hex()] for sub in s.subjects]]
                     for s in frames if s.segment == 7 and loss.at_ms - 2300 <= s.ms < loss.at_ms],
        ))
        assert actual.model_dump() == expected
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 2
