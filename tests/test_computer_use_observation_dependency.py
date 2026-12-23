"""End-to-end LivePlan._review publish-to-edge tests separating observation dependency from combat authorization."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.advice_contracts import AdviceReceipt
from src.computer_use.fast_actor.learning.attempt import Attempt, Review
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness


def _run_probe(timing: str, origin: str) -> dict:
    """Drive real LivePlan._review through publish -> pending/active -> observation_lost without hand-setting flags."""
    published_meta: list[tuple[int, tuple[int, bool] | None, tuple[int, int] | None]] = []
    calls = 0
    state: dict = {}

    def on_publish(gen: int, patch) -> None:
        if patch is None:
            return
        published_meta.append((gen, writer.pending_source, writer.pending_obs_dependency))
        if gen != 2:
            return
        src = published_meta[-1][1][0]
        if timing == 'active':
            push_live(src + 1, perf_counter())
        before = len(edges)
        retired = writer.retire_combat_policy(NS(seq=src + 2))
        state.update(before=list(edges), retired=list(retired))
        push_live(src + 3, perf_counter())
        state.update(after=edges[before:], held=sorted(writer.down), generation=writer.generation)

    writer, edges, engine, detector, view, push_live = _live_harness(
        ['s', 'd', 'mouse_left', 'mouse_right', 'w', 'shift'],
        on_publish,
    )

    def decide_live(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            d1 = (
                Drive(view='pan', keys=[], review_ms=0, button='mouse_right', hold_ms=120, interval_ms=300)
                if origin == 'combat'
                else Drive(view='pan', keys=['w'], travel=True, review_ms=0)
            )
            return Decision(kind='drive', summary='first policy', drive=d1)
        if calls == 2:
            return Decision(
                kind='drive',
                summary='R160 P103-type defer_guard multi-step chunk',
                defer_guard=True,
                drive=Drive(
                    view='pan', keys=[], review_ms=0,
                    chunk=ActionChunk(steps=[
                        ChunkAction(control='s', duration_ms=800),
                        ChunkAction(control='d', at_ms=180, duration_ms=150),
                        ChunkAction(control='mouse_left', at_ms=360, duration_ms=80),
                    ]),
                ),
            )
        return Decision(kind='blocked', summary='done')

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=5, trace=[], hud=None)
    engine.token = NS(trigger=lambda _: None)
    worker = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    worker.start()
    try:
        for seq in range(100, 235, 5):
            if not worker.is_alive():
                break
            push_live(seq, perf_counter())
            worker.join(0.012)
        if plan.failure:
            raise plan.failure
        assert not worker.is_alive() and plan.status == 'blocked' and len(published_meta) == 2
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(0.5)
    return dict(published=published_meta, **state)


@pytest.mark.parametrize('timing', ['pending', 'active'])
def test_real_live_publish_retires_combat_captured_defer_guard_chunk_without_granting_combat_auth(timing: str):
    """Gen 2 captured in active combat has combat_auth=False yet obs_dependency=(2, src), retiring cleanly in pending/active."""
    res = _run_probe(timing, 'combat')
    gen1_src, gen1_dep = res['published'][0][1], res['published'][0][2]
    gen2_src, gen2_dep = res['published'][1][1], res['published'][1][2]

    assert gen1_src[1] is True and gen1_dep == (1, gen1_src[0])
    assert gen2_src[1] is False and gen2_dep == (2, gen2_src[0])
    assert res['held'] == []
    if timing == 'pending':
        assert res['retired'] == [1, 2]
        assert ('s', True) not in res['after']
        assert ('mouse_right', False) in res['after']
    else:
        assert res['retired'] == [2]
        assert ('s', True) in res['before']
        assert ('s', False) in res['after']


@pytest.mark.parametrize('timing', ['pending', 'active'])
def test_real_live_publish_allows_same_chunk_from_traversal_origin(timing: str):
    """Same defer_guard=True chunk captured during pure traversal carries no combat obs dependency and keeps running."""
    res = _run_probe(timing, 'traversal')
    gen2_src, gen2_dep = res['published'][1][1], res['published'][1][2]

    assert gen2_src[1] is False and gen2_dep is None
    assert res['held'] == ['s']
    if timing == 'pending':
        assert ('s', True) in res['after']
    else:
        assert ('s', False) not in res['after']


def test_observation_dependency_does_not_stick_rearm_guard_or_taint_gen3_after_defer_guard():
    """Gen 1 combat -> Gen 2 defer_guard chunk (no loss) -> Gen 3 non-combat: no standby rearm, no Gen 3 taint."""
    controls = ['w', 's', 'd', 'e', 'mouse_left', 'mouse_right']
    standby = GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=60, interrupt=True)
    published_meta: list[tuple[int, tuple[int, bool] | None, tuple[int, int] | None]] = []
    gen3_state: dict = {}

    def on_publish(gen: int, patch) -> None:
        if patch is None:
            return
        published_meta.append((gen, writer.pending_source, writer.pending_obs_dependency))
        if gen == 3:
            src = writer.pending_source[0]
            push_live(src + 1, perf_counter())
            before = len(edges)
            writer.retire_combat_policy(NS(seq=src + 2))
            push_live(src + 3, perf_counter())
            gen3_state.update(after=edges[before:], held=sorted(writer.down), guard=short.guard,
                              combat_active=short.combat_active, policy_combat=writer.policy_combat,
                              obs_dep=writer.policy_obs_dependency)

    writer, edges, engine, detector, view, push_live = _live_harness(controls, on_publish)
    attempt = Attempt.__new__(Attempt)
    attempt.published_cues = {}
    attempt.directions = STANDARD
    attempt.last_view_ms = 0
    attempt.selections = []
    attempt.pending_counters = {}
    attempt.controls = tuple(controls)
    attempt.strategy = NS(default_guard=standby, detectors=NS(motor=NS(install_counter=lambda *a: None)))
    attempt.episode = Episode((320, 160), None, (), frozenset(), controls)
    short = attempt.episode.short
    short.standby_guard = standby
    short.record = lambda *a, **kw: None
    attempt.current = Review(frame=100, captured=1.0, receipt=AdviceReceipt(1, None, None), player_assisted=False)
    attempt.effects = []
    attempt.course = None
    attempt.navigator = None
    attempt.prompt = lambda *a, **kw: ('', {})
    attempt.resolve = lambda dec, drv, *a, **kw: (drv, None)
    writer.short = short

    calls = 0

    def decide_live(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive', summary='P18 travel=True with explicit guard',
                guard=standby,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=0),
            )
        if calls == 2:
            return Decision(
                kind='drive', summary='P103 defer_guard chunk', defer_guard=True,
                drive=Drive(view='pan', keys=[], review_ms=0,
                            chunk=ActionChunk(steps=[ChunkAction(control='d', duration_ms=100)])),
            )
        if calls == 3:
            return Decision(
                kind='drive', summary='Gen 3 non-combat interact after combat ended',
                drive=Drive(view='pan', keys=[], travel=False, review_ms=0,
                            chunk=ActionChunk(steps=[ChunkAction(control='e', duration_ms=600)])),
            )
        return Decision(kind='done', summary='finished')

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=6, trace=[], hud=None)
    plan.attempt = attempt
    engine.token = NS(trigger=lambda _: None)
    worker = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    worker.start()
    try:
        for seq in range(100, 320, 5):
            if not worker.is_alive():
                break
            push_live(seq, perf_counter())
            worker.join(0.012)
        if plan.failure:
            raise plan.failure
        assert not worker.is_alive() and plan.status == 'completed'
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(0.5)

    assert len(published_meta) == 3
    # Gen 1 (P18 travel=True + explicit guard): combat_auth=True, obs_dep=(1, src1)
    assert published_meta[0][1][1] is True and published_meta[0][2] == (1, published_meta[0][1][0])
    # Gen 2 (defer_guard chunk captured in Gen 1): combat_auth=False, obs_dep=(2, src2)
    assert published_meta[1][1][1] is False and published_meta[1][2] == (2, published_meta[1][1][0])
    # Gen 3 (captured during Gen 2): NO combat auth, NO standby rearm, NO inherited obs_dep, NOT stopped by loss!
    assert published_meta[2][1][1] is False and published_meta[2][2] is None
    assert gen3_state['guard'] is None and gen3_state['combat_active'] is False
    assert gen3_state['policy_combat'] is False and gen3_state['obs_dep'] is None
    assert gen3_state['held'] == ['e'] and ('e', False) not in gen3_state['after']


def test_combat_to_pure_traversal_exit_does_not_stick_combat_or_obs_dependency():
    """Leaving active combat via pure travel=True (no guard) carries combat=False and obs_dep=None."""
    published_meta: list[tuple[int, tuple[int, bool] | None, tuple[int, int] | None]] = []
    exit_state: dict = {}

    def on_publish(gen: int, patch) -> None:
        if patch is None:
            return
        published_meta.append((gen, writer.pending_source, writer.pending_obs_dependency))
        if gen == 2:
            src = writer.pending_source[0]
            push_live(src + 1, perf_counter())
            before = len(edges)
            writer.retire_combat_policy(NS(seq=src + 2))
            push_live(src + 3, perf_counter())
            exit_state.update(after=edges[before:], held=sorted(writer.down),
                              policy_combat=writer.policy_combat, obs_dep=writer.policy_obs_dependency)

    writer, edges, engine, detector, view, push_live = _live_harness(['w', 'mouse_right'], on_publish)
    calls = 0

    def decide_live(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive', summary='active combat',
                drive=Drive(view='pan', keys=[], review_ms=0, button='mouse_right', hold_ms=120, interval_ms=300),
            )
        if calls == 2:
            return Decision(
                kind='drive', summary='exit to pure traversal',
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=0),
            )
        return Decision(kind='done', summary='exited')

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=5, trace=[], hud=None)
    engine.token = NS(trigger=lambda _: None)
    worker = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    worker.start()
    try:
        for seq in range(100, 260, 5):
            if not worker.is_alive():
                break
            push_live(seq, perf_counter())
            worker.join(0.012)
        if plan.failure:
            raise plan.failure
        assert not worker.is_alive() and plan.status == 'completed'
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(0.5)

    assert published_meta[0][1][1] is True and published_meta[0][2] == (1, published_meta[0][1][0])
    assert published_meta[1][1][1] is False and published_meta[1][2] is None
    assert exit_state['policy_combat'] is False and exit_state['obs_dep'] is None
    assert exit_state['held'] == ['w'] and ('w', False) not in exit_state['after']


@pytest.mark.parametrize('prior,current,activate,expect_loss', [
    ('combat', 'deferred', 6, True),
    ('combat', 'deferred', 9, True),
    ('traversal', 'deferred', 6, False),
    ('combat', 'armed', 6, True),
])
def test_real_episode_observe_chain_triggers_loss_for_obs_dependent_without_escalating_auth(
    prior: str, current: str, activate: int, expect_loss: bool,
):
    """Real LivePlan._review -> Episode.observe chain: obs-dependent Gen 2 retires at f217; traversal keeps running."""
    controls = ['w', 's', 'd', 'mouse_left', 'mouse_right']
    ready = Event()
    calls = 0

    def on_publish(gen: int, patch) -> None:
        if patch is not None and gen == 2:
            ready.set()

    wr, bus, engine, detector, view, push_live = _live_harness(controls, on_publish)

    def decide_live(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            d1 = (Drive(view='pan', keys=[], review_ms=0, button='mouse_right')
                  if prior == 'combat' else Drive(view='pan', keys=['w'], travel=True, review_ms=0))
            return Decision(kind='drive', summary='first', drive=d1)
        d2 = Drive(view='pan', keys=[], review_ms=0, button='mouse_left' if current == 'armed' else None,
                   chunk={'steps': [dict(control='s', duration_ms=1800), dict(control='d', at_ms=650, duration_ms=120)]})
        return Decision(kind='drive', summary='second', drive=d2, defer_guard=True)

    engine.token = NS(trigger=lambda *_: None)
    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=5, trace=[], hud=None)
    worker = Thread(target=live._worker, args=(engine, detector), daemon=True)
    worker.start()
    try:
        for seq in range(100, 180):
            if ready.is_set():
                break
            push_live(seq, perf_counter())
            ready.wait(0.01)
        assert ready.is_set() and wr.generation == 1 and wr.pending[0] == 2
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(1.0)
    assert live.failure is None

    ep = Episode((320, 160), make_meter(), (), frozenset(), controls)
    wr.short = ep.short
    detector.viewport = detector.prompt_viewport = lambda image: image
    start = perf_counter() + 0.04
    obs_engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=wr, origin=wr.origin)
    reader = Thread(target=ep.observe, args=(obs_engine, detector), daemon=True)
    reader.start()
    def _step_observe(seq: int, gen: int, ts: float, img) -> None:
        wr.clock = lambda: ts
        sig = Signal(revision=1, seq=seq, captured=ts, arrived=ts, since=wr.origin, streak=2,
                     match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
                     controls=())
        with obs_engine.condition:
            wr.tick(sig, 1, Tuning(), lambda: False)
            obs_engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
            obs_engine.signal = sig
            obs_engine.condition.notify_all()
        deadline = perf_counter() + 1.0
        while perf_counter() < deadline:
            with obs_engine.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    return
            Event().wait(0.002)
        raise AssertionError(f'Episode.observe did not process frame {seq}')

    try:
        for j in range(23):
            _step_observe(200 + j, 1 if j < activate else 2, start + j * 0.05, meter_frame(0.70 if j < 8 else None))
            if j == activate and current == 'deferred':
                assert wr.policy_combat is False and ep.short.combat_active is False and ep.clock.experimenting is False
        if expect_loss:
            assert wr.visual.last_observation_loss == 217 and sorted(wr.down) == [] and ('d', True) not in bus
            if prior == 'combat' and current == 'deferred' and activate == 6:
                # An obs-dependent non-combat policy must NOT unconditionally clear an existing is_lost latch.
                wr.pending = (3, Drive(view='pan', keys=[]))
                wr.pending_source = (220, False)
                wr.pending_obs_dependency = (3, 220)
                _step_observe(223, 3, start + 23 * 0.05, meter_frame(None))
                assert ep.observation_validity.is_lost is True and ep.clock.experimenting is False
        else:
            assert wr.visual.last_observation_loss == -1 and sorted(wr.down) == ['s'] and ('d', True) in bus
    finally:
        obs_engine.cancel.set()
        with obs_engine.condition:
            obs_engine.condition.notify_all()
        reader.join(1.0)
        assert not reader.is_alive()
