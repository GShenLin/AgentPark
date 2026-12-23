"""Independent regression tests for delayed terminal invalidation of carried reactions, rechecks, and pinned reviews."""
from __future__ import annotations

from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.terminal_screen import TerminalScreenWatcher, build_terminal_screen
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, Move, Prefix
from src.computer_use.realtime.move_playbook import MoveCounter
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_combat_observation import meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_cue_rechecks import BAR, ready
from tests.test_computer_use_delayed_observation_loss import GUARD, _delayed_env
from tests.test_computer_use_journal_alignment import make_engine
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_player_timeline import sample
from tests.test_computer_use_terminal_screen_invalidation import _sig
from tests.test_computer_use_terminal_screen_watcher import encode_jpeg, structured_scene


@pytest.mark.parametrize('order', ['control', 'pending', 'active'])
def test_delayed_terminal_retires_carried_confirmed_loss_tail_without_harming_control(order: str):
    """Delayed F1050 terminal confirm cancels G1 F1000 beat-2 even after G2 activates; normal handoff keeps it."""
    writer, edges, tick = scheduler_fixture()
    short = writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *a: None)
    epoch = writer.control_epoch
    tail = ActionChunk(steps=[
        ChunkAction(control='d', duration_ms=40),
        ChunkAction(control='mouse_left', at_ms=170, duration_ms=80),
    ])
    short.publish(1, None, on_loss=tail)
    writer.pending = (1, Drive(view='pan', keys=[]))
    writer.pending_source = (900, True)
    tick(0.950)
    short.confirm_loss(1000, 1, 1.0, epoch, sample_ms=1000)
    tick(1.0)
    tick(1.045)
    assert edges == [('d', True), ('d', False)]

    short.publish(2, None)
    writer.pending = (2, Drive(view='pan', keys=['w'], travel=True, review_ms=1400))
    writer.pending_source = (1060, False)

    def retire():
        gens = writer.retire_stale_actions_for_terminal_view(_sig(1050, 1.05, 1))
        for gen in gens:
            short.retire_stale_policy(gen)
        return gens

    if order == 'pending':
        assert retire() == (1,)
    tick(1.070, generation=2)
    if order == 'active':
        assert retire() == ()
    before = list(edges)
    for at in (1.081, 1.100, 1.120, 1.145, 1.175, 1.195, 1.22, 1.266):
        tick(at, generation=2)

    assert writer.generation == 2 and writer.policy_source_frame == 1060
    assert writer.down == {'w'} and writer.awaiting_feedback_frame(1.30)
    assert before == [('d', True), ('d', False), ('w', True)]
    if order == 'control':
        assert edges[len(before):] == [('mouse_left', True), ('mouse_left', False)]
        assert short.history[-1]['state'] == 'finished'
    else:
        assert edges == before
        assert short.history[-1]['presses'] == {'d': 1}
        assert short.history[-1]['state'] == 'cancelled'
        assert writer.visual.history[-1]['policy'] == 1
        assert writer.visual.urgent is False


def test_delayed_terminal_preserves_fresh_post_terminal_reflex_and_eventless_watch():
    """Fresh reflexes (including eventless watch/hit reflexes) sourced at >= confirm frame survive delayed confirm."""
    writer, edges, tick = scheduler_fixture()
    short = writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *a: None)
    tail = ActionChunk(steps=[
        ChunkAction(control='d', duration_ms=40),
        ChunkAction(control='mouse_left', at_ms=150, duration_ms=60),
    ])
    short.publish(2, None, on_loss=tail)
    writer.pending = (2, Drive(view='pan', keys=['w'], travel=True, review_ms=1400))
    writer.pending_source = (1060, False)
    tick(1.070, generation=2)
    short.confirm_loss(1080, 2, 1.08, writer.control_epoch, sample_ms=1080)
    tick(1.080, generation=2)
    tick(1.125, generation=2)
    assert writer.retire_stale_actions_for_terminal_view(_sig(1050, 1.05, 1)) == ()
    assert writer.chunks.reflex is not None and writer.chunks.reflex.event['state'] == 'active'
    for at in (1.235, 1.305):
        tick(at, generation=2)
    assert ('mouse_left', True) in edges
    assert short.history[-1]['state'] == 'finished'

    # Eventless watch_reflex triggered on a fresh frame (>= 1050) must also retain its source_frame.
    writer.chunks.trigger_reflex(
        ActionChunk(steps=[ChunkAction(control='a', duration_ms=120)]),
        'watch_reflex', 1.40, cooldown_ms=0, source_frame=1080,
    )
    assert writer.retire_stale_actions_for_terminal_view(_sig(1050, 1.05, 1)) == ()
    assert writer.chunks.reflex is not None and writer.chunks.reflex.reason == 'watch_reflex'


@pytest.mark.parametrize(('order', 'new', 'retry', 'cutoff'), [
    ('normal', False, False, 1330), ('pending', False, False, 1330), ('active', False, False, 1330),
    ('normal', False, True, 1330), ('pending', False, True, 1330), ('active', False, True, 1330),
    ('normal', True, False, 1330), ('pending', True, False, 1330), ('active', True, False, 1330),
    ('active', False, False, 1279), ('active', False, False, 1280), ('active', False, False, 1281),
])
def test_delayed_terminal_clears_stale_rechecks_and_retries_by_crossing_frame(
    order: str, new: bool, retry: bool, cutoff: int,
):
    """Per-crossing frame filtering drops stale rechecks/retries while keeping >= cutoff and normal handoffs."""
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, hold_ms=90, cooldown_ms=400, recheck_below_ms=350)
    if retry:
        cue.update(retry_below=1, confirmations=2, hold_ms=100, cooldown_ms=420)
    old = Drive(view='pan', keys=[], cues=[cue])
    w.pending = (1, old)
    w.pending_source = (900, False)

    def at(t, level=None, hit=False, g=1):
        levels = ((0, level),) if level is not None else ()
        tick(t, 0 if hit else None, generation=g, levels=levels, bars=levels)

    at(1.0)
    at(1.10, 0.40, True)
    at(1.21, 0.28 if retry else 0.65)
    at(1.25, 0.31 if retry else 0.65)
    at(1.28, 0.35, not retry)
    at(1.33, 0.32)
    assert w.reactions.rechecks.pending[0].frame == (1100 if retry else 1280)

    w.pending = (2, Drive(view='pan', keys=['w'], cues=old.cues, review_ms=1200))
    w.pending_source = (1350, False)
    if order == 'pending':
        w.retire_stale_actions_for_terminal_view(_sig(cutoff, cutoff / 1000, 1))
    at(1.36, 0.25, g=2)
    if new:
        at(1.37, 0.69, g=2)
        at(1.39, 0.30, True, g=2)
        assert w.reactions.rechecks.pending[0].frame == 1390
    if order == 'active':
        w.retire_stale_actions_for_terminal_view(_sig(cutoff, cutoff / 1000, 1))

    before = len(edges)
    retained = [v.frame for v in w.reactions.rechecks.pending.values()]
    for t in (1.41, 1.45, 1.49, 1.53, 1.61, 1.65):
        at(t, 0.23, g=2)

    ev = w.chunks.cue_events[-1]
    assert w.generation == 2 and w.policy_source_frame == 1350 and 'w' in w.down
    assert w.awaiting_feedback_frame(1.65)
    src = 1390 if new else 1100 if retry else 1280
    if order == 'normal' or src >= cutoff:
        assert edges[before:] == [('w', False), ('d', True), ('d', False), ('w', True)]
        assert ev.get('rechecked_from') == src
    else:
        assert edges[before:] == []
        assert retained == []


@pytest.mark.parametrize(('confirm', 'activation', 'new', 'renewed'), [
    (True, 'pending', False, False),
    (True, 'active', False, False),
    (False, 'active', False, False),
    (True, 'active', True, False),
    (True, 'active', False, True),
])
def test_priority_blocked_crossing_retires_stale_1170_and_preserves_renewed_1310(
    confirm: bool, activation: str, new: bool, renewed: bool,
):
    """Delayed F1240 confirm retires carried F1100 reflex + F1170 recheck, preserving renewed F1310 and G2 'w'."""
    w, edges, tick, policy = ready()
    assert w.reactions.rechecks.pending[1].frame == 1170
    w.pending = (2, Drive(view='pan', keys=['w'], cues=policy.cues, review_ms=1500))
    w.pending_source = (1260, False)
    if activation == 'active':
        tick(1.31, cue=1 if renewed else None, generation=2, levels=((1, 0.24),))
        if renewed:
            assert w.reactions.rechecks.pending[1].frame == 1310
    if confirm:
        w.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
    if activation == 'pending':
        tick(1.31, generation=2, levels=((1, 0.24),))
    tick(1.37, cue=1 if new else None, generation=2, levels=((1, 0.23),))

    rechecked = [(e['frame'], e.get('rechecked_from')) for e in w.chunks.cue_events if e['triggered']]
    assert w.policy_source_frame == 1260 and w.drive.keys == ['w']
    assert (('d', True) in edges) is (not confirm or new or renewed)
    if confirm and not new and not renewed:
        assert ('w', True) in edges
    if renewed:
        assert (1370, 1310) in rechecked
    if confirm:
        assert all(src != 1170 for _, src in rechecked)


def _scene_with_meter(seed: int) -> np.ndarray:
    pixels = structured_scene(seed, (160, 320))
    pixels[110:, :175] = meter_frame(0.7)[110:, :175]
    return pixels


def _stub_move(number: int) -> Move:
    return Move(
        number=number, name='offline',
        prefixes=[Prefix(source='fixture', width=4, height=4, lead_ms=240, threshold=0.9,
                         verified=True, features='0' * 128)],
        recent_outcomes=[True], residuals=[0],
    )


@pytest.mark.parametrize(('active', 'confirm', 'travel', 'dense'), [
    (False, True, False, False),
    (True, True, False, False),
    (True, False, False, False),
    (True, True, True, False),
    (True, True, False, True),
])
def test_real_terminal_watcher_retires_stale_timed_guard_tail_without_observation_loss(
    active: bool, confirm: bool, travel: bool, dense: bool,
):
    """Real LivePlan + Episode + TerminalScreenWatcher clears F207 beat-2 after F218 activates, even on dense ticks."""
    other, target = _scene_with_meter(12), _scene_with_meter(56)
    reference = build_terminal_screen(encode_jpeg(target))
    assert reference is not None
    first, second = _stub_move(71), _stub_move(72)
    first.counter = MoveCounter(
        authorized=True, earliest_ms=220, latest_ms=60, interrupt=True,
        beats=[
            dict(control='d', hold_ms=100),
            dict(control='mouse_left', at_ms=635 if dense else 600, hold_ms=180 if dense else 110),
        ],
    )
    calls, edges = [], []
    reviewed, submit = Event(), Event()

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        if len(calls) == 1:
            return Decision(kind='drive', summary='old', guard=GUARD,
                            drive=Drive(view='pan', keys=['w'], travel=True, review_ms=925))
        if len(calls) == 2:
            reviewed.set()
            assert submit.wait(4)
            return Decision(
                kind='drive', summary='fresh',
                guard=None if travel else GUARD.model_copy(update={'interrupt': False}),
                drive=Drive(
                    view='pan', keys=['s'], travel=True, review_ms=2000,
                    chunk=dict(steps=[dict(control='a', duration_ms=200)]) if travel else None,
                ),
            )
        return Decision(kind='blocked', summary='end')

    with _delayed_env(decide_live, submit) as env:
        w, sh = env.writer, env.short
        env.ep.terminal_screens = TerminalScreenWatcher([reference])
        viewport = env.detector.viewport

        def show(image):
            seq = env.engine.signal.seq
            viewport(image)
            return target if confirm and seq >= 215 else other

        def detect(seq, ms, *a, **kw):
            if seq == 207 or (seq == 222 and not travel):
                return Forecast(71 if seq == 207 else 72, seq, ms, ms + 240, 0.94, 1.0, True)
            return None

        env.detector.viewport = show
        env.ep.clock.moves.update({71: first, 72: second})
        env.ep.clock.observe = detect

        def push(seq: int):
            start = len(env.edges)
            at = env.push(seq, wait=seq < 217 or seq >= 220)
            with env.engine.condition:
                if dense:
                    for delta in range(8, 50, 8):
                        w.clock = lambda d=delta: at + d / 1000
                        w.tick(env.engine.signal, 1, Tuning(), lambda: False)
                edges.extend((seq, key, down) for key, down in env.edges[start:])

        push(100)
        assert env.pub_events[1].wait(2), env.plan.failure
        push(101)
        for seq in range(200, 217):
            push(seq)
        assert w.chunks.reflex.event['frame'] == 207 and ('d', False) in env.edges
        push(217)
        assert env.seen_217.wait(2)
        push(218)
        assert reviewed.wait(2), (calls, env.plan.failure)
        submit.set()
        assert env.pub_events[2].wait(2), env.plan.failure
        if active:
            push(219)
        env.allow_217.set()
        env.wait_for_sample(217)
        assert w.visual.last_observation_loss == -1
        assert w.visual.last_terminal_view == (217 if confirm else -1)
        if not active:
            push(219)
        for seq in range(220, 234):
            push(seq)
        assert env.plan.failure is None and w.policy_source_frame == 218
        assert w.awaiting_feedback_frame(w.clock()) and not w.visual.urgent
        presses = [(f, k) for f, k, down in edges if down]
        old_tail = [f for f, k in presses if k == 'mouse_left']
        fresh = [f for f, k in presses if k == ('a' if travel else 'mouse_right')]
        assert ('s', True) in env.edges
        if confirm:
            assert not old_tail and bool(fresh)
            assert next(t for t in sh.history if t['frame'] == 207)['state'] == 'cancelled'
            if not travel:
                assert next(t for t in sh.history if t['frame'] == 222)['state'] == 'finished'
        else:
            assert bool(old_tail)


@pytest.mark.parametrize(('active', 'src', 'confirm'), [
    (False, 216, True), (False, 217, True), (False, 218, True),
    (True, 216, True), (True, 217, True), (True, 218, True),
    (False, 216, False), (True, 216, False),
])
def test_cooperative_cover_inputs_binds_review_frame_atomically_and_clears_after_completion(
    active: bool, src: int, confirm: bool,
):
    """During CooperativePlay cover_inputs wait, src < 217 cancels to fresh 220 while src >= 217 stays pinned."""
    writer, _, _, detector, view, _ = _live_harness(['w', 'd'], lambda *_: None)
    engine = make_engine()
    engine.scheduler = writer
    engine.origin = writer.origin = perf_counter() - 0.2
    if active:
        writer.pending = (1, Drive(view='pan', keys=['w'], review_ms=0))
        writer.pending_source = (100, False)
        writer.tick(_sig(101, engine.origin + 0.1, 1), 1, Tuning(), lambda: False)
        assert writer.generation == 1
    writer.partner = CooperativePlay(NS(player=NS(shared_state=lambda: (0, frozenset()))), ['w', 'd'])
    writer.partner.timeline.sample(sample(), 50)
    pixels = np.zeros((32, 32, 3), dtype=np.uint8)
    now = perf_counter() - 0.05

    def publish_frame(seq: int):
        at = now + (seq - 216) * 0.01
        engine.latest_frame = Frame(seq=seq, captured=at, arrived=at, pixels=pixels)
        engine.signal = _sig(seq, at, int(active))

    publish_frame(src)
    pin = engine.latest_frame.captured
    seen = []

    def decide_live(**kw):
        seen.append((kw['images'][-1][0], kw['cancel'].is_set()))
        return Decision(kind='blocked', summary='finished')

    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=1, trace=[], hud=None)
    thread = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    thread.start()
    try:
        with engine.condition:
            assert engine.condition.wait_for(lambda: engine.requested_through == pin, 2), plan.failure
            assert writer.visual.review_frame == src
            token = writer.visual.review
            publish_frame(220)
            if confirm:
                writer.retire_stale_actions_for_terminal_view(_sig(217, now + 0.01, int(active)))
            writer.partner.timeline.sample(sample(), 300)
            engine.verified_through = engine.latest_frame.captured
            engine.condition.notify_all()
        thread.join(2)
        assert not thread.is_alive() and plan.failure is None, plan.failure
        expected = 220 if (confirm and src < 217) else src
        assert len(seen) == 1 and seen[0][0].endswith(f'f{expected}') and not seen[0][1]
        assert token.is_set() is (confirm and src < 217)
        assert writer.visual.review_frame is None
    finally:
        engine.token.trigger('closed')
        with engine.condition:
            engine.condition.notify_all()
        thread.join(2)
