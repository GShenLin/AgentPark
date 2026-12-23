"""Desensitized end-to-end tests for TacticalActor observation-validity across discontinuities and permissions."""
from __future__ import annotations

from collections import deque
from threading import Condition, Event, Thread
from time import monotonic, perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_key_prompt import keycap
from tests.test_computer_use_live_cadence import scheduler_fixture

_WATCH = lambda idx: dict(bindings=[idx], region=dict(left=120, top=80, right=900, bottom=890), hold_ms=90)
_PLAN = lambda idx=1: dict(binding=idx, hold_ms=170, earliest_ms=320, latest_ms=170, interrupt=True)


def _run_tactical_scenario(
    reviews: list[Choice],
    *,
    metered: bool = True,
    setup_fn,
) -> dict:
    """Run real Episode.observe + TacticalActor + PromptReader + ShortHorizon + DriveScheduler on mock edges."""
    controls = ['f', 'e', 'w', 'g']
    ep = Episode((320, 160), make_meter() if metered else None, (), frozenset(), controls)
    ep.clock.moves[3] = Move.model_construct(number=3, name='swing', prefixes=[])
    advisor = NS(fast_note=None)
    bind = NS(context=lambda allowed: [['combat', k, 'press', 'mock', 'observed', None] for k in ('f', 'e')])
    queue = deque(reviews)
    client = NS(structured_review=lambda *a, **kw: queue.popleft(), close=lambda: None)
    tick_done = Event()

    class _SyncActor(TacticalActor):
        def tick(self, *a, **kw):
            super().tick(*a, **kw)
            tick_done.set()

    actor = _SyncActor(lambda: client, 'offline', advisor, bind)
    ep.tactics = actor
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=320, height=160), controls=controls)
    writer.short = ep.short
    base = perf_counter()
    writer.origin = base
    engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=writer, origin=base)
    detector = NS(viewport=lambda px: px, prompt_viewport=lambda px: px, panorama=NS(estimate=None))
    worker = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    worker.start()

    def publish(gen: int, allow_prompt: bool, experiment: bool = False, *,
                guard: GuardPlan | None = None, carried: bool = False, travel: bool = False):
        with engine.condition:
            ep.short.publish(
                gen, None, allow_prompt=allow_prompt, allow_experiment=experiment,
                guard=guard, carried_standby=carried, combat_active=bool(experiment or guard),
            )
            writer.pending = (gen, Drive(view='pan', keys=['w'] if travel else [], travel=travel))
            writer.pending_source = (gen * 10, bool(experiment or guard))

    def step(seq: int, ms: int, level: float | None, *, fx: bool = False, show_cap: bool = False):
        ts = base + ms / 1000
        writer.clock = lambda: ts
        tick_done.clear()
        g = ep.short.generation
        img = meter_frame(level, obscured=fx)
        detector.prompt_viewport = (lambda px: keycap('F', 126 + seq % 2)) if show_cap else (lambda px: px)
        sig = Signal(
            revision=1, seq=seq, captured=ts, arrived=ts, since=base, streak=2, controls=(),
            match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=g, offset=None),
        )
        with engine.condition:
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
            engine.signal = sig
            engine.condition.notify_all()
        assert tick_done.wait(4.0), seq
        for th in actor.workers:
            th.join(3.0)
            assert not th.is_alive()
        assert ep.latest is not None and ep.latest.sample.frame == seq
        return ep.latest.sample

    try:
        setup_fn(NS(
            ep=ep, actor=actor, writer=writer, engine=engine, advisor=advisor,
            publish=publish, step=step, queue=queue,
        ))
        return dict(
            ep=ep, actor=actor, writer=writer, edges=list(edges),
            events=[dict(e) for e in actor.events],
            watch=actor.watch,
            guard=ep.short.guard,
            guard_source=ep.short.guard_source,
            pinned=list(ep.retrieval.pinned),
            obs_loss=writer.visual.last_observation_loss,
            interactions=list(ep.short.history),
        )
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(3.0)
        actor.close()
        assert not worker.is_alive()


@pytest.mark.parametrize('mode', ['travel_watch', 'travel_decline', 'revoke', 'permitted_watch'])
def test_permission_aware_cross_segment_expiry_clears_old_watch_recall_and_carried_guard(mode: str):
    """Unauthorized watch/plan never early-returns expired_observation; authorized stale watch expires cleanly."""
    reviews = [
        Choice(interaction=_WATCH(1) if mode.startswith('travel') else None, experiment=None,
               used_note=False, reason='first', recall=[3]),
        Choice(interaction=_WATCH(2) if mode in ('travel_watch', 'revoke', 'permitted_watch') else None,
               experiment=_PLAN(1) if mode == 'travel_decline' else None,
               used_note=False, reason='second', recall=[]),
    ]

    def run(ctx):
        ctx.publish(1, allow_prompt=True, experiment=True)
        for n in range(90, 95):
            ctx.step(n, 1000 + (n - 90) * 55, 0.65)
        assert ctx.ep.retrieval.pinned == (3,)
        carry = GuardPlan(control='g', hold_ms=255, earliest_ms=350, latest_ms=180, interrupt=True) if mode == 'revoke' else None
        ctx.publish(
            2, allow_prompt=(mode == 'permitted_watch'),
            experiment=(not mode.startswith('travel')),
            guard=carry, carried=(carry is not None), travel=mode.startswith('travel'),
        )
        ctx.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=10, cancel=Event(), text='update')
        ctx.step(100, 1275, 0.65)
        ctx.step(101, 1560, None)  # >180ms discontinuity -> seg 2
        ctx.step(102, 1615, None)
        if mode.startswith('travel'):
            ctx.publish(3, allow_prompt=True)
            for k in range(5):
                ctx.step(110 + k, 1670 + k * 55, None, show_cap=True)

    res = _run_tactical_scenario(reviews, setup_fn=run)
    second = res['events'][1]
    assert res['obs_loss'] == -1
    if mode == 'travel_watch':
        assert second['status'] == 'deferred' and second['watching'] is False
        assert res['watch'] is None and res['pinned'] == []
        assert res['edges'] == [('w', True), ('w', False)] and res['interactions'] == []
    elif mode == 'travel_decline':
        assert second['status'] == 'declined' and second['watching'] is False
        assert res['watch'] is None and res['pinned'] == []
        assert res['edges'] == [('w', True), ('w', False)] and res['interactions'] == []
    elif mode == 'revoke':
        assert second['status'] == 'deferred' and second['guard_applied'] is True and second['guard_active'] is False
        assert res['guard'] is None and res['watch'] is None and res['pinned'] == []
    else:
        assert second['status'] == 'expired_observation'
        assert second['expiry'] == {'stage': 'apply', 'reason': 'observation_interrupted'}
        assert res['watch'] is None and res['pinned'] == [3]


@pytest.mark.parametrize('mode', [
    'same_policy_control', 'same_policy_missed', 'same_policy_transient',
    'never_established_metered', 'unmetered', 'fresh_post_gap',
])
def test_established_combat_observation_dependency_across_source_miss_and_counterexamples(mode: str):
    """Established seg-1 combat anchor covers 1-frame f100 miss without blocking unestablished, transient, or fresh plans."""
    reviews = [
        Choice(interaction=None, experiment=_PLAN(2) if mode.startswith('same_policy') else None,
               used_note=False, reason='first', recall=[3]),
        Choice(interaction=None, experiment=_PLAN(1), used_note=False, reason='second', recall=[]),
    ]

    def run(ctx):
        ctx.publish(1, allow_prompt=True, experiment=True)
        init_level = None if mode in ('never_established_metered', 'unmetered') else 0.65
        for n in range(90, 95):
            ctx.step(n, 1000 + (n - 90) * 55, init_level)
        if not mode.startswith('same_policy'):
            ctx.publish(2, allow_prompt=False, experiment=True)
        if mode == 'fresh_post_gap':
            # Cross discontinuity to seg 2 (f99 triggers fresh seg-2 proposal with no anchor), then apply after seg 3 gap.
            ctx.step(99, 1500, None)
            ctx.step(100, 1780, None)  # seg 3
            ctx.step(101, 1835, None)
            return
        ctx.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=10, cancel=Event(), text='update')
        src_level = None if mode in ('same_policy_missed', 'same_policy_transient', 'never_established_metered', 'unmetered') else 0.65
        ctx.step(100, 1275, src_level)
        ctx.step(101, 1330 if mode == 'same_policy_transient' else 1560, None)
        ctx.step(102, 1385 if mode == 'same_policy_transient' else 1615, None)

    res = _run_tactical_scenario(reviews, metered=(mode != 'unmetered'), setup_fn=run)
    second = res['events'][1]
    assert res['obs_loss'] == -1
    if mode in ('same_policy_control', 'same_policy_missed'):
        assert second['status'] == 'expired_observation'
        assert second['expiry'] == {'stage': 'apply', 'reason': 'observation_interrupted'}
        assert res['guard'] is not None and res['guard'].control == 'e' and res['guard_source'] == 90
        assert res['pinned'] == [3]
    else:
        expected_src = 99 if mode == 'fresh_post_gap' else 100
        assert second['status'] == 'armed'
        assert res['guard'] is not None and res['guard'].control == 'f' and res['guard_source'] == expected_src
        assert res['pinned'] == []


@pytest.mark.parametrize('apply_kind,apply_level,apply_fx', [
    ('positive', 0.40, False),
    ('zero', 0.0, False),
    ('obscured', None, True),
])
def test_cross_segment_recovery_arms_via_real_independent_meter_images(apply_kind: str, apply_level: float | None, apply_fx: bool):
    """Real meter_frame + make_meter() measurements (positive, 0.0, obscured=True) reconfirm anchor across segment break."""
    reviews = [
        Choice(interaction=None, experiment=None, used_note=False, reason='first', recall=[3]),
        Choice(interaction=None, experiment=_PLAN(1), used_note=False, reason='second', recall=[]),
    ]
    observed_apply = []

    def run(ctx):
        ctx.publish(1, allow_prompt=True, experiment=True)
        for n in range(90, 95):
            ctx.step(n, 1000 + (n - 90) * 55, 0.65)
        ctx.publish(2, allow_prompt=False, experiment=True)
        ctx.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=10, cancel=Event(), text='update')
        ctx.step(100, 1275, 0.65)
        ctx.step(101, 1560, None)  # discontinuity -> seg 2
        s = ctx.step(102, 1615, apply_level, fx=apply_fx)
        observed_apply.append((s.segment, s.level, s.obscured))
        ctx.ep.short.offer_contact(Forecast(3, 103, 1650, 1900, 0.8, 1.0, False), ctx.ep.clock.moves[3], 2, 2.0, ctx.writer.control_epoch)

    res = _run_tactical_scenario(reviews, setup_fn=run)
    seg, level, obscured = observed_apply[0]
    assert seg == 2
    if apply_kind == 'positive':
        assert level is not None and level > 0.3 and obscured is False
    elif apply_kind == 'zero':
        assert level == 0.0 and obscured is False
    else:
        assert level is None and obscured is True
    assert res['events'][1]['status'] == 'armed'
    assert res['guard'] is not None and res['guard'].control == 'f' and res['guard_source'] == 100
    assert res['ep'].short.opportunities[-1]['status'] == 'scheduled'


def test_confirmed_loss_takes_precedence_and_fresh_explicit_guard_is_retained():
    """Confirmed observation_lost expires as expired_encounter; independent explicit guard on G2 stays retained."""
    # 1) Confirmed observation_lost watermark takes precedence over observation_interrupted.
    reviews = [
        Choice(interaction=None, experiment=None, used_note=False, reason='first', recall=[3]),
        Choice(interaction=None, experiment=_PLAN(1), used_note=False, reason='second', recall=[]),
    ]

    def run_confirmed(ctx):
        ctx.publish(1, allow_prompt=True, experiment=True)
        for n in range(90, 95):
            ctx.step(n, 1000 + (n - 90) * 55, 0.65)
        ctx.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=10, cancel=Event(), text='update')
        ctx.step(100, 1275, 0.65)
        with ctx.engine.condition:
            ctx.writer.visual.last_observation_loss = 101
        ctx.step(101, 1560, None)
        ctx.step(102, 1615, None)

    res1 = _run_tactical_scenario(reviews, setup_fn=run_confirmed)
    assert res1['events'][1]['status'] == 'expired_encounter'
    assert res1['events'][1]['expiry'] == {'stage': 'apply', 'reason': 'encounter_advanced'}
    assert res1['guard'] is None

    # 2) Independent fresh explicit guard on G2 is retained (guard_retained), never cleared by G1's stale proposal.
    explicit_g = GuardPlan(control='g', hold_ms=220, earliest_ms=300, latest_ms=100, interrupt=True)
    reviews2 = [
        Choice(interaction=None, experiment=None, used_note=False, reason='first', recall=[3]),
        Choice(interaction=None, experiment=_PLAN(1), used_note=False, reason='second', recall=[]),
    ]

    def run_explicit(ctx):
        ctx.publish(1, allow_prompt=True, experiment=True)
        for n in range(90, 95):
            ctx.step(n, 1000 + (n - 90) * 55, 0.65)
        ctx.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=10, cancel=Event(), text='update')
        ctx.step(100, 1275, 0.65)
        # Main Actor publishes G2 with explicit guard 'g' (allow_experiment=False, allow_refine=False).
        ctx.publish(2, allow_prompt=False, experiment=False, guard=explicit_g, carried=False)
        ctx.step(101, 1560, None)
        ctx.step(102, 1615, None)

    res2 = _run_tactical_scenario(reviews2, setup_fn=run_explicit)
    assert res2['events'][1]['status'] == 'guard_retained'
    assert res2['guard'] == explicit_g and res2['guard_source'] is None
