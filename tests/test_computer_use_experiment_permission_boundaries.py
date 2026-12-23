"""Offline event-barrier regressions for off-lock Episode.sample experiment permission isolation."""
from __future__ import annotations

import base64
from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_move_clock import film, trained

CONTROLS = ['w', 'a', 's', 'd', 'f']
GUARD = GuardPlan(control='f', hold_ms=150, earliest_ms=180, latest_ms=60, interrupt=True)


def _run_experiment_boundary_case(
    order: str,
    *,
    authorized: bool = True,
    first: bool = False,
    source: int = 146,
) -> dict:
    """Pause f145 off-lock while a later guard policy publishes and verify MoveClock isolation."""
    go, stop, submitted, gate, release = Event(), Event(), Event(), Event(), Event()
    published = {1: Event(), 2: Event()}
    pubs: list[tuple] = []
    calls: list[str] = []
    samples: list[dict] = []
    edge_log: list[tuple[int, str, bool]] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            pubs.append((gen, writer.pending_source, writer.pending_obs_dependency))
            published[gen].set()

    writer, edges, eng, det, view, _ = _live_harness(CONTROLS, on_publish)
    eng.token = NS(trigger=lambda *_: stop.set())
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    moves = trained().moves
    assert len(moves) == 1 and not moves[0].validated
    ep = attempt.episode = Episode((192, 112), None, (), frozenset(), CONTROLS, moves=moves)
    short = writer.short = ep.short
    short.standby_guard = GUARD

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    clip = film(8).samples
    frame_map = {f: clip[(f - 100) if f < 130 else (f - 130 if f <= 145 else f - 131)] for f in range(100, 157)}
    frame_map[146] = clip[18]
    pixels = {f: s.decode() for f, s in frame_map.items()}
    view.live_image = lambda frame: (
        f'f{frame.seq}', 'image/jpeg', base64.b64encode(frame_map[frame.seq].jpeg).decode('ascii'),
    )

    def viewport(img):
        if img is pixels[145]:
            gate.set()
            assert go.wait(4.0)
        return img

    det.viewport = det.prompt_viewport = viewport

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        if len(calls) == 1:
            return Decision(
                kind='drive', summary='travel', guard=GUARD if first else None,
                drive=Drive(view='pan', keys=['a'], travel=True, review_ms={146: 1768, 145: 1740, 144: 1700}[source]),
            )
        if len(calls) == 2:
            submitted.set()
            assert release.wait(4.0)
            return Decision(
                kind='drive', summary='second', guard=GUARD if authorized else None,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=3000),
            )
        return Decision(kind='blocked', summary='done')

    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=6, trace=[], hud=None)
    live.attempt = attempt
    main = Thread(target=live._worker, args=(eng, det), daemon=True)
    reader = Thread(target=ep.observe, args=(eng, det), daemon=True)
    start = perf_counter() + 0.05
    writer.origin = eng.origin = start - 0.100

    def wait_sample(seq: int) -> None:
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    samples.append(dict(
                        seq=seq, experimenting=ep.clock.experimenting, next_probe=ep.clock.next_probe,
                        peaks=[p.frame for p in ep.clock.peaks.values()],
                    ))
                    return
            Event().wait(0.001)
        raise AssertionError((seq, calls, live.failure))

    def push(seq: int, wait: bool = True) -> None:
        ms = (seq - 100) * 40 if seq <= 145 else (1815 if seq == 146 else (seq - 101) * 40)
        t = start + ms / 1000
        with eng.condition:
            before = len(edges)
            writer.clock = lambda: t
            match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=det.generation, offset=None)
            sig = Signal(revision=1, seq=seq, captured=t, arrived=t, since=writer.origin,
                         streak=2, match=match, controls=())
            eng.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=pixels[seq])
            eng.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            edge_log.extend((seq, k, down) for k, down in edges[before:])
            eng.condition.notify_all()
        if wait:
            wait_sample(seq)

    def allow() -> None:
        assert submitted.wait(3.0), (calls, live.failure)
        release.set()
        assert published[2].wait(3.0), (calls, live.failure)

    reader.start()
    main.start()
    try:
        push(100)
        assert published[1].wait(3.0), (calls, live.failure)
        for seq in range(101, 145):
            push(seq)
        if source == 144:
            allow()
        push(145, wait=False)
        assert gate.wait(3.0)
        if source == 146:
            push(146, wait=False)
        if source != 144:
            assert submitted.wait(3.0), (calls, live.failure)
            if order == 'publish':
                allow()
        go.set()
        wait_sample(145)
        if source != 144 and order == 'sample':
            allow()
        if source != 146:
            push(146, wait=False)
        for seq in range(147, 157):
            push(seq)
        assert live.failure is None and pubs[1][1][0] == source
        return dict(
            f145=next(s for s in samples if s['seq'] == 145),
            forecasts=[(f.frame, f.peak_frame) for f in ep.forecasts],
            edges=edge_log,
            f_pressed=any(k == 'f' and down for _, k, down in edge_log),
        )
    finally:
        go.set()
        release.set()
        eng.cancel.set()
        with eng.condition:
            eng.condition.notify_all()
        main.join(2.0)
        reader.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


@pytest.mark.parametrize('order,authorized,first,source,expect_experiment', [
    ('sample', True, False, 146, False),
    ('publish', True, False, 146, False),
    ('sample', True, False, 145, False),
    ('publish', True, False, 145, False),
    ('sample', True, False, 144, True),
    ('publish', True, False, 144, True),
    ('sample', True, True, 146, True),
    ('publish', True, True, 146, True),
])
def test_offlock_sample_does_not_inherit_later_policy_experiment_permission(
    order: str, authorized: bool, first: bool, source: int, expect_experiment: bool,
):
    """Paused G1 traversal frame never sees G2's later guard to reset MoveClock cooldown or press guard early."""
    res = _run_experiment_boundary_case(order, authorized=authorized, first=first, source=source)
    f145 = res['f145']
    if expect_experiment:
        assert f145['experimenting'] is True and f145['peaks'] == [145]
        assert (147, 145) in res['forecasts'] and res['f_pressed'] is True
    else:
        assert f145['experimenting'] is False and f145['next_probe'] == 5040 and f145['peaks'] == []
        assert res['forecasts'] == [(116, 115)] and res['f_pressed'] is False


def test_episode_sample_explicit_experiment_allowed_false_ignores_offlock_short_guard():
    """Direct Episode.sample with experiment_allowed=False must not peek at mutable short.guard."""
    ep = Episode((192, 112), None, (), frozenset(), CONTROLS, moves=trained().moves)
    clip = film(8).samples
    ep.sample(100, 1760, clip[0].decode(), 1, record_trace=False, combat_context=False, experiment_allowed=False)
    ep.clock.next_probe = 5040
    ep.short.publish(2, None, guard=GUARD, captured_ms=1800)
    ep.sample(101, 1800, clip[15].decode(), 1, record_trace=False, combat_context=False, experiment_allowed=False)
    assert ep.clock.experimenting is False and ep.clock.next_probe == 5040
    ep.sample(102, 1840, clip[16].decode(), 2, record_trace=False, combat_context=True, experiment_allowed=True)
    assert ep.clock.experimenting is True and ep.clock.next_probe == 0
