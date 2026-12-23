"""Desensitized tests for TacticalActor mixed-permission observation expiry, watch cleanup, and guard revocation."""
from __future__ import annotations

from dataclasses import replace
from threading import Event
from time import monotonic, perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.tactics import Choice, Proposal
from src.computer_use.fast_actor.learning.tactics_apply import evaluate_tactical_proposal
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.key_prompt import Watch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_tactical_observation_validity import _PLAN, _WATCH, _run_tactical_scenario

EXPLICIT_G = GuardPlan(control='g', hold_ms=185, earliest_ms=320, latest_ms=120, interrupt=True)


def _choice(guard: int | None = None, watch: int | None = None, recall: tuple[int, ...] = ()) -> Choice:
    return Choice(
        experiment=_PLAN(guard) if guard else None,
        interaction=_WATCH(watch) if watch else None,
        used_note=False,
        reason='offline',
        recall=list(recall),
    )


def _run_mixed_case(kind: str, variant: str) -> dict:
    """Exercise real Attempt.commit -> Episode.observe -> PromptReader -> TacticalActor -> DriveScheduler."""
    guard_test = kind == 'revoke'
    cross = variant != 'continuous'
    recover = variant in ('recovered', 'fresh_prompt')
    explicit = variant == 'new_explicit'
    initial = _choice(1 if guard_test else None, None if guard_test else 1, (3,))
    offer_guard = None if guard_test or variant in ('no_plan', 'replace', 'fresh_prompt') else 2
    offer_watch = 2 if (guard_test and variant != 'no_watch') or variant == 'replace' else None
    if variant == 'double':
        offer_guard = offer_watch = 2
    if variant == 'fresh_prompt':
        offer_watch = 1
    out: dict = {'frames': {}, 'offer': None}

    def setup(c):
        sh = c.ep.short
        attempt = _make_attempt(STANDARD, list(sh.controls), EXPLICIT_G)
        attempt.episode = c.ep

        def commit(gen: int, at: int, **kw):
            drive = Drive(view='pan', keys=[])
            dec = Decision(kind='drive', drive=drive, summary='offline', **kw)
            with c.engine.condition:
                attempt.current = replace(attempt.current, frame=at, captured=perf_counter())
                attempt.commit(dec, gen, None, drive=drive)
                c.writer.pending = (gen, drive)
                c.writer.pending_source = (at, sh.combat_active)

        def step(n: int, ms: int, level: float | None, *, cap: bool = False):
            c.step(n, ms, level, show_cap=cap)
            out['frames'][n] = dict(
                watch=c.actor.watch.source_frame if c.actor.watch else None,
                guard=sh.guard.control if sh.guard else None,
                combat=sh.combat_active,
                pinned=list(c.ep.retrieval.pinned),
                prompt_pending=sh.prompt is not None,
            )

        commit(1, 80, guard=EXPLICIT_G if guard_test else None)
        for n in range(90, 95):
            step(n, 1000 + (n - 90) * 55, 0.65)
        assert c.ep.retrieval.pinned == (3,)
        if not explicit:
            commit(
                2, 94,
                guard=None if guard_test or variant in ('replace', 'fresh_prompt') else EXPLICIT_G,
                defer_prompt=(kind == 'disabled' or variant == 'prompt_off'),
            )
        c.advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=94, cancel=Event(), text='review')
        step(100, 1275, 0.65)
        if explicit:
            commit(2, 100, guard=EXPLICIT_G)
        start = 1560 if cross else 1330
        show_old_cap = kind == 'same_tick' and variant != 'fresh_prompt'
        step(101, start, None, cap=show_old_cap)
        step(102, start + 55, 0.65 if recover else None, cap=show_old_cap)
        assert not c.queue
        if guard_test:
            t = start + 55
            sh.offer_contact(
                Forecast(3, 102, t, t + 430, 0.95, 1.0, False),
                c.ep.clock.moves[3], 2, c.writer.origin + t / 1000, c.writer.control_epoch,
            )
            for i in range(1, 11):
                step(102 + i, t + 55 * i, 0.65 if (recover or i >= 7) else None)
            out['offer'] = sh.opportunities[-1]['status']
        else:
            if kind == 'disabled':
                commit(3, 102, defer_guard=True)
            for i in range(1, 7):
                step(102 + i, start + 55 + 55 * i, 0.65 if recover else None, cap=True)

    res = _run_tactical_scenario([initial, _choice(offer_guard, offer_watch)], setup_fn=setup)
    assert res['obs_loss'] == -1 and len(res['events']) == 2
    out.update(second=res['events'][1], edges=res['edges'], interactions=res['interactions'])
    return out


@pytest.mark.parametrize('kind,variant', [
    ('disabled', 'gap'),
    ('disabled', 'double'),
    ('same_tick', 'gap'),
    ('same_tick', 'replace'),
    ('same_tick', 'double'),
])
def test_expired_proposal_clears_superseded_watch_preventing_same_tick_or_g3_resurrection(kind: str, variant: str):
    """Expired cross-segment proposals clear the prior F90 watch so neither F102 same-tick nor G3 can fire stale f."""
    res = _run_mixed_case(kind, variant)
    f102 = res['frames'][102]
    assert res['second']['status'] == 'expired_observation'
    assert res['second']['expiry'] == {'stage': 'apply', 'reason': 'observation_interrupted'}
    assert res['second']['watching'] is False and res['second']['guard_armed'] is False
    assert f102['watch'] is None and f102['prompt_pending'] is False and f102['pinned'] == [3]
    if variant != 'replace':
        assert f102['guard'] == 'g'
    assert res['edges'] == [] and res['interactions'] == []


def test_recovered_fresh_prompt_and_normal_cross_gen_watch_reuse_still_fire():
    """Positive controls: recovered F100 prompt fires with actor_frame=100; untouched F90 watch reuses across G2."""
    fresh = _run_mixed_case('same_tick', 'fresh_prompt')
    assert fresh['second']['status'] == 'armed' and fresh['frames'][102]['watch'] == 100
    assert fresh['edges'] == [('f', True), ('f', False)]
    assert [(ev['reason'], ev.get('actor_frame'), ev['control']) for ev in fresh['interactions']] == [
        ('key_prompt', 100, 'f'),
    ]

    # No second proposal arrives on G2 -> F90 watch stays active across G1->G2 and fires legitimately.
    def setup_reuse(c):
        c.publish(1, allow_prompt=True, experiment=False)
        for n in range(90, 95):
            c.step(n, 1000 + (n - 90) * 55, 0.65)
        assert c.actor.watch is not None and c.actor.watch.source_frame == 90
        c.publish(2, allow_prompt=True, experiment=False)
        for i in range(6):
            c.step(100 + i, 1275 + i * 55, 0.65, show_cap=True)

    reused = _run_tactical_scenario([_choice(watch=1)], setup_fn=setup_reuse)
    assert reused['edges'] == [('f', True), ('f', False)]
    assert [(ev['reason'], ev.get('actor_frame'), ev['control']) for ev in reused['interactions']] == [
        ('key_prompt', 90, 'f'),
    ]


def test_expired_watch_does_not_block_empty_guard_revocation_while_preserving_double_and_new_explicit():
    """Empty-guard revoke runs even when companion watch expires, while non-empty expired plan and new explicit g survive."""
    rev = _run_mixed_case('revoke', 'gap')
    assert rev['second']['status'] == 'expired_observation' and rev['second']['guard_applied'] is True
    assert rev['second']['guard_active'] is False and rev['second']['guard_armed'] is False
    assert rev['frames'][102]['guard'] is None and rev['frames'][102]['combat'] is False
    assert rev['frames'][102]['pinned'] == [3] and rev['offer'] == 'declined' and rev['edges'] == []

    dbl = _run_mixed_case('revoke', 'double')
    assert dbl['second']['status'] == 'expired_observation' and dbl['second']['guard_applied'] is False
    assert dbl['frames'][102]['guard'] == 'f' and dbl['frames'][102]['pinned'] == [3]
    assert dbl['offer'] == 'scheduled' and dbl['edges'] == [('f', True), ('f', False)]

    exp = _run_mixed_case('revoke', 'new_explicit')
    assert exp['second']['status'] == 'expired_observation' and exp['second']['guard_applied'] is False
    assert exp['frames'][102]['guard'] == 'g' and exp['frames'][102]['pinned'] == [3]
    assert exp['offer'] == 'scheduled' and exp['edges'] == [('g', True), ('g', False)]


def test_evaluate_tactical_proposal_pure_contract():
    """Pure tactics_apply evaluator cleanly separates arming rejection from watch cleanup and empty-guard revocation."""
    ep_ev = Event()
    watch = Watch(
        control='e', controls=('e',), area=Rectangle(left=0, top=0, right=100, bottom=100),
        hold_ms=90, source_frame=100,
    )
    plan_e = GuardPlan(control='e', hold_ms=170, earliest_ms=320, latest_ms=170, interrupt=True)
    plan_f = GuardPlan(control='f', hold_ms=170, earliest_ms=320, latest_ms=170, interrupt=True)
    short = NS(
        generation=2, appointment=None, allow_prompt=True, allow_experiment=False, allow_refine=True,
        guard=plan_f, guard_explicit=False, controls=frozenset({'e', 'f', 'g'}), directions=STANDARD,
    )
    p_revoke = Proposal(ep_ev, 0.0, 1, None, {'frame': 100}, watch, source_segment=0, source_anchor_present=True)
    d_revoke = evaluate_tactical_proposal(
        p_revoke, short, ep_ev, 2, segment=1, anchor_present=False, elapsed_sec=0.1, max_age_sec=10.0,
    )
    assert d_revoke.action == 'reject' and d_revoke.status == 'expired_observation'
    assert d_revoke.clear_watch is True and d_revoke.revoke_guard is True and d_revoke.apply_recall is False

    short_no_guard = NS(**{**short.__dict__, 'guard': None})
    d_no_guard = evaluate_tactical_proposal(
        p_revoke, short_no_guard, ep_ev, 2, segment=1, anchor_present=False, elapsed_sec=0.1, max_age_sec=10.0,
    )
    assert d_no_guard.action == 'reject' and d_no_guard.clear_watch is True and d_no_guard.revoke_guard is False

    p_double = Proposal(ep_ev, 0.0, 1, plan_e, {'frame': 100}, watch, source_segment=0, source_anchor_present=True)
    d_double = evaluate_tactical_proposal(
        p_double, short, ep_ev, 2, segment=1, anchor_present=False, elapsed_sec=0.1, max_age_sec=10.0,
    )
    assert d_double.action == 'reject' and d_double.clear_watch is True and d_double.revoke_guard is False

    short_explicit = NS(**{**short.__dict__, 'guard_explicit': True})
    d_explicit = evaluate_tactical_proposal(
        p_revoke, short_explicit, ep_ev, 2, segment=1, anchor_present=False, elapsed_sec=0.1, max_age_sec=10.0,
    )
    assert d_explicit.action == 'reject' and d_explicit.clear_watch is True and d_explicit.revoke_guard is False
