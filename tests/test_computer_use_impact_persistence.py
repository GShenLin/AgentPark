"""Isolation, durability, concurrency, and failure regressions for per-impact archive persistence."""
from __future__ import annotations

import gc
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning import impact_store, library
from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.damage_replay import DamageReplay
from src.computer_use.fast_actor.learning.impact_store import impacts_path_for, invalidate_index, parse_impact_lines
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.phase_match import Study, View
from src.computer_use.realtime.resource_signal import Loss
from tests.test_computer_use_damage_replay import samples


def _make_study(index: int, *, lead_override: int | None = None, anchor: int | None = 9) -> Study:
    win = ResponseWindow(control='x', companion='v', hold_ms=160, earliest_ms=220, latest_ms=60)
    ev = ImpactEvidence(
        key=f'{index:032x}', response=win, before=0.9, after=0.8, reaction_ms=25, gap_ms=420,
        press_lead_ms=-32, release_lead_ms=-192, overlap=False, missing_companion=False,
        predicted_move=1, predicted_frame=90 + index,
        parent_key=(f'{index - 1:032x}' if index > 0 else None),
        predicted_error_ms=-18, previous_request_ms=110,
    )
    target = 110 if lead_override is None else lead_override
    horizon = 350 if anchor is not None else None
    timing = TimingProposal(
        evidence=ev, finding='late', anchor_frame=anchor, observed_horizon_ms=horizon,
        target_lead_ms=target if anchor is not None else None,
        after_anchor_ms=(horizon - target) if horizon is not None else None,
        next_test='advance' if anchor is not None else 'require_visual_cue',
    )
    cands = ([View(subject=1, anchor=anchor, lead_ms=350, span_ms=200, poses=('ab' * 600), threshold=0.72, margin=0.14)]
             if anchor is not None else [])
    return Study(frame=100 + index, at_ms=4000 + index * 40, tested=12, passes=48, candidates=cands, timing=timing)


class _Ticker:
    def __init__(self):
        self._stop = threading.Event()
        self._gaps: list[float] = []
        self._thread: threading.Thread | None = None

    def start(self):
        self._stop.clear()
        self._gaps = []

        def _run():
            prev = time.perf_counter()
            while not self._stop.is_set():
                time.sleep(0.001)
                now = time.perf_counter()
                self._gaps.append((now - prev) * 1000.0)
                prev = now

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()

    def finish(self) -> float:
        self._stop.set()
        assert self._thread is not None
        self._thread.join(timeout=2.0)
        return max(self._gaps) if self._gaps else 0.0


def _measure_writes(fn, count: int) -> list[tuple[float, float, list[float]]]:
    gc_events: list[list[float | int | None]] = []

    def _gc_cb(phase, info):
        if phase == 'start':
            gc_events.append([info['generation'], time.perf_counter(), None])
        elif phase == 'stop' and gc_events:
            gc_events[-1][2] = (time.perf_counter() - float(gc_events[-1][1])) * 1000.0

    gc.callbacks.append(_gc_cb)
    rows: list[tuple[float, float, list[float]]] = []
    try:
        for idx in range(count):
            gc_events.clear()
            ticker = _Ticker()
            ticker.start()
            started = time.perf_counter()
            fn(idx)
            wall_ms = (time.perf_counter() - started) * 1000.0
            max_tick_ms = ticker.finish()
            gen2_ms = [round(float(e[2]), 1) for e in gc_events if e[0] == 2 and e[2] is not None]
            rows.append((round(wall_ms, 2), round(max_tick_ms, 2), gen2_ms))
    finally:
        gc.callbacks.remove(_gc_cb)
    return rows


def test_synthetic_long_archive_isolates_per_impact_writes_from_live_ticker(tmp_path):
    app = 'a' * 64
    profile = tmp_path / 'profile.json'
    journal_path = tmp_path / 'learning' / f'{app}.json'
    initial = [_make_study(i) for i in range(668)]
    write_record(journal_path, Journal(application=app, latest=150, plan=None, reviews=[], references=[], impacts=initial))
    assert journal_path.stat().st_size > 1_500_000

    # Warm archive just as Campaign.__init__ calls Archive.restore() before live sampling starts.
    invalidate_index(journal_path)
    archive = Archive(profile, app)
    archive.restore(Strategy())
    assert len(archive.impacts) == 668

    new_rows = _measure_writes(lambda k: archive.record_impacts([_make_study(2000 + k)]), 13)
    assert all(not gen2 for _, _, gen2 in new_rows), new_rows
    assert max(tick for _, tick, _ in new_rows) < 20.0, new_rows
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 13
    assert len(archive.impacts) == 681

    strategy = Strategy()
    strategy.number = 151
    archive.save(strategy)
    assert journal_path.stat().st_size < 10_000
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 681

    invalidate_index(journal_path)
    next_round = Archive(profile, app)
    next_round.restore(Strategy())
    assert len(next_round.impacts) == 681

    split_new_rows = _measure_writes(lambda k: next_round.record_impacts([_make_study(3000 + k)]), 13)
    assert all(not gen2 for _, _, gen2 in split_new_rows), split_new_rows
    assert max(tick for _, tick, _ in split_new_rows) < 20.0, split_new_rows

    dup_rows = _measure_writes(lambda _k: next_round.record_impacts([next_round.impacts[-1]]), 13)
    assert all(not gen2 for _, _, gen2 in dup_rows), dup_rows
    assert max(tick for _, tick, _ in dup_rows) < 20.0, dup_rows
    assert len(parse_impact_lines(next_round.impacts_path.read_bytes())) == 694

    invalidate_index(journal_path)
    reloaded = Archive(profile, app)
    reloaded.restore(Strategy())
    expected_keys = (
        [f'{i:032x}' for i in range(668)]
        + [f'{2000 + k:032x}' for k in range(13)]
        + [f'{3000 + k:032x}' for k in range(13)]
    )
    assert [s.timing.evidence.key for s in reloaded.impacts] == expected_keys


def _wait_for_job_count(replay: DamageReplay, count: int, *, timeout: float) -> None:
    with replay.condition:
        done = replay.condition.wait_for(lambda: len(replay.jobs) >= count, timeout=timeout)
    assert done is True, f'DamageReplay did not reach {count} job(s) within {timeout:g}s: {replay.stats()}'


def test_damage_replay_with_long_archive_persists_immediately_without_gen2_stall(tmp_path):
    app = 'b' * 64
    profile = tmp_path / 'profile.json'
    journal_path = tmp_path / 'learning' / f'{app}.json'
    initial = [_make_study(i) for i in range(668)]
    write_record(journal_path, Journal(application=app, latest=10, plan=None, reviews=[], references=[], impacts=initial))
    invalidate_index(journal_path)

    archive = Archive(profile, app)
    archive.restore(Strategy())
    persist_latencies_ms: list[float] = []

    def timed_persist(studies):
        t0 = time.perf_counter()
        try:
            return archive.record_impacts(studies)
        finally:
            persist_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    replay = DamageReplay()
    replay.persist = timed_persist
    frames = list(samples())
    try:
        # Phase 1: Real worker cold startup (and any bounded retry) + immediate live persistence before finish().
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), frames, 7)
        _wait_for_job_count(replay, 1, timeout=replay.single_item_budget_s)
        stats1 = replay.stats()
        assert stats1['completed'] == 1 and stats1['tasks'][0]['durable'] is True, stats1
        assert not replay.closed
        assert len(persist_latencies_ms) == 1 and persist_latencies_ms[0] < 200.0, persist_latencies_ms

        # Phase 2: Measure warm live per-impact submission, immediate persistence, and gen2/ticker isolation
        # without conflating OS process cold-start wait with per-impact persistence stalls.
        rows = _measure_writes(
            lambda _k: (
                replay.submit(Loss(53, 2120, 2160, 0.8, 0.7), frames, 7),
                _wait_for_job_count(replay, 2, timeout=replay._request_timeout_s + 2.0),
            ),
            1,
        )
        assert not rows[0][2], rows
        assert rows[0][1] < 25.0, rows
        assert len(persist_latencies_ms) == 2 and persist_latencies_ms[1] < 200.0, persist_latencies_ms
        stats = replay.stats()
        assert stats['completed'] == 2 and all(t['durable'] is True for t in stats['tasks']), stats
        assert stats['jobs'][1]['reused'] is True and stats['jobs'][1]['startup_ms'] == 0
        assert not replay.closed
        invalidate_index(journal_path)
        fresh = Archive(profile, app)
        fresh.restore(Strategy())
        assert len(fresh.impacts) == 670
        assert [s.timing.evidence.key for s in fresh.impacts[-2:]] == [t['key'] for t in stats['tasks']]
    finally:
        replay.finish()


def test_legacy_migration_preserves_exact_order_and_handles_repeated_saves(tmp_path):
    app = 'c' * 64
    profile = tmp_path / 'profile.json'
    journal_path = tmp_path / 'learning' / f'{app}.json'
    legacy = [_make_study(1), _make_study(2), _make_study(3)]
    write_record(journal_path, Journal(application=app, latest=4, plan=None, reviews=[], references=[], impacts=legacy))
    invalidate_index(journal_path)

    archive = Archive(profile, app)
    archive.restore(Strategy())
    assert archive.record_impacts([_make_study(4), _make_study(5)]) is True
    assert [s.timing.evidence.key for s in archive.impacts] == [f'{i:032x}' for i in (1, 2, 3, 4, 5)]

    strategy = Strategy()
    strategy.number = 5
    archive.save(strategy)
    assert Journal.model_validate_json(journal_path.read_bytes()).impacts == []
    assert [s.timing.evidence.key for s in parse_impact_lines(archive.impacts_path.read_bytes())] == [
        f'{i:032x}' for i in (1, 2, 3, 4, 5)
    ]

    assert archive.record_impacts([_make_study(6)]) is True
    strategy.number = 6
    archive.save(strategy)
    invalidate_index(journal_path)
    fresh = Archive(profile, app)
    fresh.restore(Strategy())
    assert [s.timing.evidence.key for s in fresh.impacts] == [f'{i:032x}' for i in (1, 2, 3, 4, 5, 6)]


def test_multithread_concurrent_record_impacts_and_save_consistency(tmp_path):
    app = 'd' * 64
    profile = tmp_path / 'profile.json'
    seed = Archive(profile, app)
    seed.save(Strategy())

    errors: list[BaseException] = []
    barrier = threading.Barrier(5)

    def _writer(worker_id: int):
        local = Archive(profile, app)
        try:
            barrier.wait(timeout=5.0)
            for idx in range(15):
                assert local.record_impacts([_make_study(worker_id * 100 + idx)]) is True
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def _saver():
        local = Archive(profile, app)
        try:
            barrier.wait(timeout=5.0)
            for rev in range(1, 12):
                st = Strategy()
                st.number = rev
                local.save(st)
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(w,)) for w in range(1, 5)] + [threading.Thread(target=_saver)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)
        assert not t.is_alive()
    assert not errors

    invalidate_index(seed.path)
    final = Archive(profile, app)
    restored = Strategy()
    final.restore(restored)
    assert restored.number == 11
    expected = {f'{w * 100 + idx:032x}' for w in range(1, 5) for idx in range(15)}
    persisted = parse_impact_lines(final.impacts_path.read_bytes())
    assert len(persisted) == len(expected) == len(final.impacts)
    assert {s.timing.evidence.key for s in final.impacts} == expected


def test_multiprocess_concurrent_record_impacts_and_cross_process_conflict(tmp_path):
    app = 'e' * 64
    profile = tmp_path / 'profile.json'
    worker_script = (
        'import sys\nfrom pathlib import Path\n'
        'from src.computer_use.fast_actor.learning.archive import Archive\n'
        'from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal\n'
        'from src.computer_use.realtime.phase_match import Study, View\n'
        'profile, app, start, count, lead = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])\n'
        'arch = Archive(profile, app)\n'
        'win = ResponseWindow(control="x", companion="v", hold_ms=160, earliest_ms=220, latest_ms=60)\n'
        'for i in range(start, start + count):\n'
        '    ev = ImpactEvidence(key=f"{i:032x}", response=win, before=0.9, after=0.8, reaction_ms=25, press_lead_ms=-32)\n'
        '    tp = TimingProposal(evidence=ev, finding="late", anchor_frame=9, observed_horizon_ms=350, target_lead_ms=lead, after_anchor_ms=350-lead, next_test="advance")\n'
        '    view = View(subject=1, anchor=9, lead_ms=350, span_ms=200, poses="ab"*600, threshold=0.72, margin=0.14)\n'
        '    arch.record_impacts([Study(frame=100+i, at_ms=4000+i*40, tested=12, passes=48, candidates=[view], timing=tp)])\n'
    )
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    p1 = subprocess.Popen([sys.executable, '-c', worker_script, str(profile), app, '1', '20', '110'], env=env, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, '-c', worker_script, str(profile), app, '101', '20', '110'], env=env, stderr=subprocess.PIPE, text=True)
    _, err1 = p1.communicate(timeout=30)
    _, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    archive = Archive(profile, app)
    archive.restore(Strategy())
    expected = {f'{i:032x}' for i in list(range(1, 21)) + list(range(101, 121))}
    assert len(archive.impacts) == 40 and {s.timing.evidence.key for s in archive.impacts} == expected

    p3 = subprocess.run([sys.executable, '-c', worker_script, str(profile), app, '1', '1', '120'],
                        env=env, capture_output=True, text=True, timeout=20)
    assert p3.returncode != 0 and 'Conflicting replay for an existing impact.' in p3.stderr
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 40


def test_conflicts_validation_corruption_and_write_failures_are_explicit(tmp_path, monkeypatch):
    app = 'f' * 64
    profile = tmp_path / 'profile.json'
    archive = Archive(profile, app)
    s1, s2, s1_conflict = _make_study(1, lead_override=110), _make_study(2, lead_override=110), _make_study(1, lead_override=120)

    assert archive.record_impacts([s1]) is True
    assert archive.record_impacts([s1]) is True
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 1

    with pytest.raises(ValueError, match='Conflicting replay for an existing impact.'):
        archive.record_impacts([s2, s1_conflict])
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 1 and len(archive.impacts) == 1

    with pytest.raises(ValueError, match='Impact has no timing assessment.'):
        archive.record_impacts([s2.model_copy(update=dict(timing=None))])
    with pytest.raises(ValueError, match='Impact anchor does not reference a replay phase.'):
        archive.record_impacts([s2.model_copy(update=dict(candidates=[]))])

    wrong_app = Archive(profile, '0' * 64)
    wrong_app.path, wrong_app.impacts_path = archive.path, archive.impacts_path
    with pytest.raises(ComputerUseError, match='Mismatched application history.'):
        wrong_app.record_impacts([s2])

    real_fsync = os.fsync
    monkeypatch.setattr(impact_store.os, 'fsync', lambda _fd: (_ for _ in ()).throw(OSError('simulated disk flush failure')))
    with pytest.raises(OSError, match='simulated disk flush failure'):
        archive.record_impacts([s2])
    monkeypatch.setattr(impact_store.os, 'fsync', real_fsync)
    assert len(parse_impact_lines(archive.impacts_path.read_bytes())) == 1 and len(archive.impacts) == 1

    replay = DamageReplay()
    replay.persist = lambda _studies: (_ for _ in ()).throw(OSError('disk full'))
    try:
        replay.submit(Loss(48, 1920, 1960, 0.9, 0.8), list(samples()), 7)
        _wait_for_job_count(replay, 1, timeout=replay.single_item_budget_s)
        stats = replay.stats()
        assert stats['completed'] == 0 and stats['jobs'][0]['status'] == 'failed'
        assert 'disk full' in stats['jobs'][0]['error'] and stats['tasks'][0]['status'] == 'failed'
    finally:
        replay.finish()

    with archive.impacts_path.open('ab') as handle:
        handle.write(b'{"partial": true')
    invalidate_index(archive.path)
    with pytest.raises(ValueError, match='Truncated impact record'):
        Archive(profile, app).restore(Strategy())

    archive.impacts_path.write_bytes(b'{"broken": 1}\n')
    invalidate_index(archive.path)
    with pytest.raises(ValidationError):
        Archive(profile, app).restore(Strategy())


def test_library_inventory_archive_and_import_with_split_impact_store(tmp_path, monkeypatch):
    root = tmp_path / 'space-test'
    monkeypatch.setattr(library, 'project_root', lambda: root)
    app = '9' * 64
    archive = Archive(root / 'bindings', app)
    archive.save(Strategy())
    archive.record_impacts([_make_study(1), _make_study(2)])

    row, = library.inventory()['records']
    assert row['kind'] == 'learning' and row['impact_count'] == 2 and len(row['impact_timings']) == 2
    old_rev = row['revision']

    archive.record_impacts([_make_study(3)])
    with pytest.raises(ValueError, match='Memory changed'):
        library.change(library.Mutation(kind='learning', key=app, space='test', revision=old_rev, action='archive'))

    dest = tmp_path / 'space-import'
    assert library.import_profile(root, dest)[0]['written'] is True
    imported = Archive(dest / 'bindings', app)
    imported.restore(Strategy())
    assert len(imported.impacts) == 3

    res2 = library.import_profile(root, dest)
    assert res2[0]['written'] is False and not res2[0]['conflicts']

    archive.record_impacts([_make_study(4)])
    res3 = library.import_profile(root, dest)
    assert res3[0]['written'] is False and res3[0]['conflicts'] == ['existing learning']

    fresh_row, = library.inventory()['records']
    library.change(library.Mutation(kind='learning', key=app, space='test', revision=fresh_row['revision'], action='archive'))
    assert not archive.path.exists() and not impacts_path_for(archive.path).exists()
    assert len(list((root / 'history' / 'learning').glob('*.json'))) == 1
    assert len(list((root / 'history' / 'learning').glob('*.impacts.jsonl'))) == 1
