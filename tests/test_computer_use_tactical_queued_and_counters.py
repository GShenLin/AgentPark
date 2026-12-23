"""Desensitized offline regressions for withdrawn-watch queued prompt hits and G2 per-move counter isolation."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
from threading import Condition, Event, Thread
from time import monotonic, perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import KeyHit, Watch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move
from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_key_prompt import keycap
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_move_clock import setup_guard
from tests.test_computer_use_tactical_observation_validity import _PLAN, _WATCH, _run_tactical_scenario

EXPLICIT_G = GuardPlan(control='g', hold_ms=185, earliest_ms=320, latest_ms=120, interrupt=True)
COUNTER_E = CounterProposal(
    move_id=3,
    beats=[CounterBeat(control='e', at_ms=0, hold_ms=120)],
    earliest_ms=320,
    latest_ms=120,
    interrupt=True,
    reason='offline',
)


def _watch_choice(keys: list[int] | None, *, defend: bool = False, pin: bool = False) -> Choice:
    return Choice(
        experiment=_PLAN(2) if defend else None,
        interaction=dict(bindings=keys, region=dict(left=120, top=80, right=900, bottom=890), hold_ms=90) if keys else None,
        used_note=False,
        reason='offline',
        recall=[3] if pin else [],
    )


def _run_queued_prompt_case(mode: str, multi: bool) -> dict:
    """Exercise F90 queued prompt hits across primary/alternate keys and observe-before-write vs write-before-observe."""
    controls = ['f', 'e', 'g', 'w']
    ep = Episode((320, 160), make_meter(), (), frozenset(), controls)
    ep.clock.moves[3] = Move.model_construct(number=3, name='swing', prefixes=[])
    sh = ep.short
    attempt = _make_attempt(STANDARD, controls, EXPLICIT_G)
    attempt.episode = ep
    arrived, resume, sampled = Event(), Event(), Event()
    answers = deque([_watch_choice([2, 1] if multi else [1], pin=True)])
    if mode != 'unchanged':
        answers.append(_watch_choice(None if mode == 'guard' else [2], defend=(mode != 'replace')))

    def respond(*a, **kw):
        if len(answers) == 1 and mode != 'unchanged':
            arrived.set()
            assert resume.wait(4.0)
        return answers.popleft()

    class _SyncActor(TacticalActor):
        def tick(self, *a, **kw):
            super().tick(*a, **kw)
            sampled.set()

    advisor = NS(fast_note=None)
    labels = NS(context=lambda _: [['combat', k, 'press', 'mock', 'observed', None] for k in ('f', 'e')])
    ep.tactics = actor = _SyncActor(lambda: NS(structured_review=respond, close=lambda: None), 'offline', advisor, labels)
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=320, height=160), controls=controls)
    writer.origin = base = perf_counter()
    writer.short = sh
    engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=writer, origin=base)
    detector = NS(viewport=lambda x: x, prompt_viewport=lambda x: x, panorama=NS(estimate=None))
    reader = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    reader.start()
    f103_before_write: dict = {}

    def commit(gen: int, at: int) -> None:
        drv = Drive(view='pan', keys=[])
        dec = Decision(kind='drive', drive=drv, summary='offline', guard=EXPLICIT_G if gen == 2 else None)
        with engine.condition:
            attempt.current = replace(attempt.current, frame=at, captured=perf_counter())
            attempt.commit(dec, gen, None, drive=drv)
            writer.pending, writer.pending_source = (gen, drv), (at, sh.combat_active)

    def step(seq: int, ms: int, level: float | None, cap: str | None = None, *, late: bool = False) -> None:
        ts = base + ms / 1000
        writer.clock = lambda: ts
        sampled.clear()
        img = meter_frame(level)
        detector.prompt_viewport = (lambda px: keycap(cap, 126 + seq % 2)) if cap else (lambda px: px)
        sig = Signal(
            revision=1, seq=seq, captured=ts, arrived=ts, since=base, streak=2, controls=(),
            match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=sh.generation, offset=None),
        )
        with engine.condition:
            if not late:
                writer.tick(sig, 1, Tuning(), lambda: False)
            engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
            engine.signal = sig
            engine.condition.notify_all()
        assert sampled.wait(4.0), seq
        if seq == 100 and mode != 'unchanged':
            assert arrived.wait(3.0)
        else:
            if seq == 101:
                resume.set()
            for th in actor.workers:
                th.join(3.0)
                assert not th.is_alive()
        if seq == 103:
            f103_before_write.update(
                watch=actor.watch.source_frame if actor.watch else None,
                pending=sh.prompt[0].watch.source_frame if sh.prompt else None,
                pinned=list(ep.retrieval.pinned),
                edges=list(edges),
            )
        if late:
            with engine.condition:
                writer.tick(sig, 1, Tuning(), lambda: False)

    try:
        commit(1, 80)
        for n in range(90, 95):
            step(n, 1000 + (n - 90) * 55, 0.65)
        assert actor.watch is not None and actor.watch.source_frame == 90
        commit(2, 94)
        if mode != 'unchanged':
            advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=94, cancel=Event(), text='review')
        step(100, 1275, 0.65)
        step(101, 1560, None, 'F')
        step(102, 1615, None, 'F')
        assert sh.prompt is not None and sh.prompt[1].frame == 102 and edges == []
        assert (sh.prompt[0].watch is actor.watch) is (not multi)
        step(103, 1670, 0.65 if mode == 'recovery' else None, late=(mode != 'issued'))
        for i in range(1, 7):
            step(103 + i, 1670 + i * 55, 0.65 if mode == 'recovery' else None, 'E' if mode == 'recovery' else None)
        assert not answers and writer.visual.last_observation_loss == -1
        return dict(f103=f103_before_write, status=actor.events[-1]['status'], edges=list(edges), history=list(sh.history))
    finally:
        resume.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        reader.join(3.0)
        actor.close()
        assert not reader.is_alive()


@pytest.mark.parametrize('mode', ['guard', 'replace', 'double', 'unchanged', 'issued', 'recovery'])
@pytest.mark.parametrize('multi', [False, True])
def test_withdrawn_or_replaced_watch_drops_unissued_queued_hit_for_primary_and_alternate_keys(mode: str, multi: bool):
    """Unissued F90 prompt hits are dropped when F103 withdraws/replaces the watch, while unchanged/issued/recovery hold."""
    res = _run_queued_prompt_case(mode, multi)
    exp = {'unchanged': 'f', 'issued': 'f', 'recovery': 'e'}.get(mode)
    if mode not in ('unchanged', 'recovery'):
        assert res['status'] == 'expired_observation' and res['f103']['watch'] is None and res['f103']['pinned'] == [3]
    if mode == 'unchanged':
        assert res['f103']['watch'] == 90 and res['f103']['pending'] == 90
    else:
        assert res['f103']['pending'] is None
    if mode == 'recovery':
        assert res['status'] == 'armed' and res['f103']['watch'] == 100
    if mode == 'issued':
        assert res['f103']['edges'] == [('f', True)]
    assert res['edges'] == ([(exp, True), (exp, False)] if exp else [])
    assert [ev['actor_frame'] for ev in res['history']] == ([100 if exp == 'e' else 90] if exp else [])


def _run_counter_case(mode: str, carried: bool) -> dict:
    """Compare G1 empty-guard + watch expiry against G2 independent move_counters/adopt_counters authorization."""
    out: dict = {}

    def pick(guard=None, watch=None, recall=()):
        return Choice(
            experiment=_PLAN(guard) if guard else None,
            interaction=_WATCH(watch) if watch else None,
            used_note=False, recall=list(recall), reason='offline',
        )

    def setup(c):
        sh = c.ep.short
        move = c.ep.clock.moves[3] = setup_guard()[4].model_copy(update={'number': 3})
        attempt = _make_attempt(STANDARD, list(sh.controls), EXPLICIT_G)
        attempt.episode = c.ep
        attempt.strategy.detectors.motor.moves = [move]
        attempt.pending_counters = {3: COUNTER_E.to_move_counter(sh.controls, authorized=False)}

        def commit(gen: int, at: int, **kw):
            drv = Drive(view='pan', keys=[])
            dec = Decision(kind='drive', drive=drv, summary='offline', **kw)
            with c.engine.condition:
                attempt.current = replace(attempt.current, frame=at, captured=perf_counter())
                drv, branch = attempt.resolve(dec, drv, c.writer.scope, None, None)
                attempt.commit(dec, gen, branch, drive=drv)
                c.writer.pending, c.writer.pending_source = (gen, drv), (at, sh.combat_active)

        commit(1, 80, guard=EXPLICIT_G if carried else None, move_counters=[COUNTER_E] if mode == 'old' else [])
        for i in range(5):
            c.step(90 + i, 1000 + 55 * i, 0.65)
        c.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=94, cancel=Event(), text='review')
        c.step(100, 1275, 0.65)
        c.step(101, 1560, None)
        commit(
            2, 101,
            guard=EXPLICIT_G if mode == 'explicit' else None,
            adopt_counters=[3] if mode == 'adopt' else [],
            move_counters=[COUNTER_E] if mode in ('author', 'double') else [],
        )
        c.step(102, 1615, None)
        out['applied'] = dict(guard=sh.guard.control if sh.guard else None, active=sh.combat_active, pinned=list(c.ep.retrieval.pinned))
        sh.offer_contact(Forecast(3, 102, 1615, 2045, 0.95, 1.0, False), move, 2, c.writer.origin + 1.615, c.writer.control_epoch)
        out['offer'] = sh.opportunities[-1]['status']
        for i in range(1, 12):
            for offset in range(8, 55, 8):
                ts = c.writer.origin + (1615 + 55 * (i - 1) + offset) / 1000
                with c.engine.condition:
                    c.writer.clock = lambda: ts
                    c.writer.tick(c.engine.signal, 1, Tuning(), lambda: False)
            c.step(102 + i, 1615 + 55 * i, 0.65)

    data = _run_tactical_scenario([pick(1 if carried else None, recall=[3]), pick(1 if mode == 'double' else None, 2), pick()], setup_fn=setup)
    assert data['obs_loss'] == -1
    out.update(event=data['events'][1], edges=data['edges'])
    return out


@pytest.mark.parametrize('mode,carried', [
    ('author', False), ('author', True),
    ('adopt', False), ('adopt', True),
    ('double', False), ('double', True),
    ('explicit', False), ('explicit', True),
    ('old', True), ('carry', True),
])
def test_cross_gen_empty_guard_revoke_preserves_g2_explicit_counters_and_revokes_stale_carried(mode: str, carried: bool):
    """G2 move_counters/adopt_counters survive G1 empty-guard expiry while G1-only counters/guards are cleanly revoked."""
    res = _run_counter_case(mode, carried)
    key = 'e' if mode in ('author', 'adopt', 'double') else 'g' if mode == 'explicit' else None
    assert res['event']['status'] == 'expired_observation' and res['applied']['pinned'] == [3]
    assert res['edges'] == ([(key, True), (key, False)] if key else [])
    assert res['offer'] == ('scheduled' if key else 'declined')
    assert res['applied']['active'] is bool(key)
    if mode in ('author', 'adopt', 'old', 'carry'):
        assert res['applied']['guard'] is None
    if mode in ('author', 'adopt') and not carried:
        assert res['event']['guard_applied'] is False
    elif mode in ('author', 'adopt', 'old', 'carry') and carried:
        assert res['event']['guard_applied'] is True


def test_clear_pending_prompt_preserves_unrelated_hit_and_same_gen_revoke_clears_explicit_counters():
    """Unrelated queued hits are never dropped; same-generation fresh revoke clears combat_active even with explicit counters."""
    sh = ShortHorizon(frozenset(), ['e', 'f', 'g'], lambda *a, **kw: None)
    area = Rectangle(left=120, top=80, right=900, bottom=890)
    w90 = Watch('e', area, 90, 90, controls=('e', 'f'))
    w95 = Watch('e', area, 90, 95, controls=('e', 'f'))
    sh.prompt = (KeyHit(w95, (200, 200), 0.9, 0.2, 101), NS(frame=102), 1.0, Event())
    assert sh.clear_pending_prompt_for_watch(w90) is False and sh.prompt is not None
    assert sh.clear_pending_prompt_for_watch(w95) is True and sh.prompt is None

    sh.publish(2, None, guard=EXPLICIT_G, allow_experiment=True, combat_active=True, explicit_counters=True)
    sh.apply_tactical_guard(None, frame=100, keep_explicit_counters=True)
    assert sh.guard is None and sh.combat_active is True
    sh.apply_tactical_guard(None, frame=105, keep_explicit_counters=False)
    assert sh.guard is None and sh.combat_active is False
