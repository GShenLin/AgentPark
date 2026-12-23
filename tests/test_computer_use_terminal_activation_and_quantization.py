"""Portable offline regressions for pending-vs-active terminal retirement order and quantized terminal-screen admission.

Independent of .runtime or external review scripts; uses only synthetic images and simulated inputs.
"""
from __future__ import annotations

import json
from threading import Event

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.learning.archive import Journal
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.route_memory import _decode_signature, _encode_signature, match_signature, view_signature
from src.computer_use.fast_actor.terminal_screen import (
    TerminalScreen,
    build_terminal_screen,
    decode_terminal_signature,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_cue_rechecks import BAR
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_terminal_screen_invalidation import _sig
from tests.test_computer_use_terminal_screen_watcher import (
    _assessment_payload,
    _clip_with_jpegs,
    _fake_result,
    encode_jpeg,
    structured_scene,
)


def _run_activation_case(mode: str, when: str, cutoff: int, binding: str = 'same'):
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, hold_ms=90, cooldown_ms=400, recheck_below_ms=350)
    cues = [cue] if mode != 'hit' else []
    if mode == 'hit':
        w.reactions.config = CombatReflex(
            on_hit='chunk',
            hit_chunk=dict(steps=[dict(control='d', at_ms=165, duration_ms=60)]),
        )
    elif mode == 'delay':
        cue.update(delay_ms=160, hold_ms=55)
    elif mode == 'retry':
        cue.update(retry_below=1, confirmations=2, hold_ms=100, cooldown_ms=420)

    old = Drive(view='pan', keys=['a'], cues=cues)
    w.pending = (1, old)
    w.pending_source = (900, False)

    def at(ms: int, level: float | None = None, hit: bool = False, g: int = 1):
        lv = ((0, level),) if level is not None and cues else ()
        tick(
            ms / 1000.0,
            0 if hit else None,
            generation=g,
            levels=lv,
            bars=lv,
            status_revision=int(mode == 'hit' and ms >= 1280),
        )

    at(1000)
    if mode in ('cross', 'retry'):
        at(1100, 0.4, True)
        at(1210, 0.28 if mode == 'retry' else 0.65)
        at(1250, 0.31 if mode == 'retry' else 0.65)
    at(1280, 0.35, mode in ('cross', 'delay'))
    at(1330, 0.32)

    source = 1100 if mode == 'retry' else 1280
    if mode in ('cross', 'retry'):
        assert w.reactions.rechecks.pending[0].frame == source
        assert ('d', True) in edges and ('d', False) in edges
    else:
        assert w.chunks.reflex is not None and ('d', True) not in edges
        if mode == 'hit':
            assert w.chunks.reflex.event is None and w.chunks.reflex.source_frame == source
        else:
            assert w.chunks.reflex.event['frame'] == source

    review = w.review_snapshot(1.35)
    if binding == 'take_over':
        assert mode == 'delay' and review['active_reaction']['frame'] == source
        w.take_over_frame = review['active_reaction']['frame']

    w.pending = (
        2,
        Drive(view='pan', keys=['w'], cues=old.cues if binding != 'removed' else [], review_ms=1200),
    )
    w.pending_source = (1350, False)

    baseline = len(edges)
    if when == 'pending':
        gens = w.retire_stale_actions_for_terminal_view(_sig(cutoff, cutoff / 1000.0, 1))
        assert gens == (1,)
    at(1360, 0.25, g=2)
    if when == 'active':
        gens = w.retire_stale_actions_for_terminal_view(_sig(cutoff, cutoff / 1000.0, 1))
        assert gens == ()

    before = len(edges)
    for t in range(1370, 1661, 10):
        at(t, 0.23, g=2)
    after = edges[before:]
    assert not any(k not in ('w', 'a') and down for k, down in edges[baseline:before])
    assert sum(int(down) for k, down in after if k == 'd') <= 1
    assert w.generation == 2 and w.policy_source_frame == 1350 and w.down == {'w'}
    assert w.awaiting_feedback_frame(1.66) and not w.visual.urgent

    expect_d = (when == 'normal' or source >= cutoff) and binding == 'same'
    observed_d = ('d', True) in after
    assert observed_d is expect_d
    if observed_d and mode in ('cross', 'retry'):
        assert w.chunks.cue_events[-1].get('rechecked_from') == source
    if mode == 'delay' and binding == 'take_over':
        assert w.chunks.cue_events[-1]['state'] == 'withdrawn'


@pytest.mark.parametrize('mode', ['cross', 'retry', 'delay', 'hit'])
@pytest.mark.parametrize('when', ['pending', 'active'])
@pytest.mark.parametrize('offset', [-1, 0, 1])
def test_pending_and_active_terminal_retirement_agree_on_exact_source_bounds(mode: str, when: str, offset: int):
    """Pending-successor retirement matches active-successor retirement at cutoff = source-1, source, source+1."""
    source = 1100 if mode == 'retry' else 1280
    _run_activation_case(mode, when, source + offset, 'same')


@pytest.mark.parametrize('mode', ['cross', 'retry', 'delay', 'hit'])
def test_normal_no_confirmation_and_binding_change_or_take_over_controls(mode: str):
    """No-confirmation continuation, removed cue bindings, and explicit take_over stay exact across pending/active."""
    source = 1100 if mode == 'retry' else 1280
    _run_activation_case(mode, 'normal', source + 1, 'same')
    if mode != 'hit':
        for when in ('pending', 'active'):
            _run_activation_case(mode, when, source - 1, 'removed')
    if mode == 'delay':
        for when in ('pending', 'active'):
            _run_activation_case(mode, when, source - 1, 'take_over')


def test_retired_g1_releases_old_keys_immediately_and_never_fires_before_g2_activates_or_after_abandonment():
    """Between pending retirement and G2 activation, G1 releases held keys immediately without firing carried reflexes early."""
    # Case 1: G1 holds 'a' while a delayed hit_reflex (due at 1360) is pending; retiring G1 must release 'a' on 1370 without firing 'd' early.
    wh, edges_h, tick_h = scheduler_fixture()
    wh.reactions.config = CombatReflex(
        on_hit='chunk',
        hit_chunk=dict(steps=[dict(control='d', at_ms=80, duration_ms=55)], preempt_movement=False),
    )
    wh.pending = (1, Drive(view='pan', keys=['a']))
    wh.pending_source = (900, False)
    tick_h(1.0, generation=1)
    tick_h(1.28, generation=1, status_revision=1)
    assert wh.down == {'a'} and wh.chunks.reflex is not None
    wh.pending = (2, Drive(view='pan', keys=['w'], review_ms=1200))
    wh.pending_source = (1350, False)
    assert wh.retire_stale_actions_for_terminal_view(_sig(1279, 1.279, 1)) == (1,)
    before_gap_h = len(edges_h)
    tick_h(1.37, generation=1, status_revision=1)
    assert ('a', False) in edges_h[before_gap_h:] and wh.down == set()
    assert ('d', True) not in edges_h[before_gap_h:]
    # Abandoning G2 clears the carried bridge so 'd' never fires.
    wh.pending = None
    tick_h(1.39, generation=1, status_revision=1)
    assert wh.chunks.reflex is None and ('d', True) not in edges_h

    # Case 2: Delayed cue with take_over on G2 must not fire during retired-G1 gap, then withdraws on G2 activation.
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, hold_ms=55, delay_ms=80, cooldown_ms=400, recheck_below_ms=350)
    old = Drive(view='pan', keys=['a'], cues=[cue])
    w.pending = (1, old)
    w.pending_source = (900, False)
    tick(1.0, generation=1, levels=((0, 0.7),), bars=((0, 0.7),))
    tick(1.28, 0, generation=1, levels=((0, 0.35),), bars=((0, 0.35),))
    assert w.chunks.reflex is not None
    w.take_over_frame = 1280
    w.pending = (2, Drive(view='pan', keys=['w'], cues=old.cues, review_ms=1200))
    w.pending_source = (1350, False)
    assert w.retire_stale_actions_for_terminal_view(_sig(1279, 1.279, 1)) == (1,)
    tick(1.37, generation=1, levels=((0, 0.30),), bars=((0, 0.30),))
    assert w.down == set() and ('d', True) not in edges

    tick(1.38, generation=2, levels=((0, 0.30),), bars=((0, 0.30),))
    tick(1.45, generation=2, levels=((0, 0.30),), bars=((0, 0.30),))
    assert ('d', True) not in edges
    assert w.chunks.cue_events[-1]['state'] == 'withdrawn'
    assert w.down == {'w'}

    # Case 3: A stricter second retire before G2 activates drops the previously kept F1280 reflex.
    w2, edges2, tick2 = scheduler_fixture()
    w2.pending = (1, Drive(view='pan', keys=[], cues=[cue]))
    w2.pending_source = (900, False)
    tick2(1.0, generation=1, levels=((0, 0.7),), bars=((0, 0.7),))
    tick2(1.28, 0, generation=1, levels=((0, 0.35),), bars=((0, 0.35),))
    w2.pending = (2, Drive(view='pan', keys=['w'], cues=[cue], review_ms=1200))
    w2.pending_source = (1350, False)
    w2.retire_stale_actions_for_terminal_view(_sig(1279, 1.279, 1))
    assert w2.chunks.reflex is not None
    w2.retire_stale_actions_for_terminal_view(_sig(1281, 1.281, 1))
    assert w2.chunks.reflex is None
    tick2(1.38, generation=2, levels=((0, 0.30),), bars=((0, 0.30),))
    tick2(1.45, generation=2, levels=((0, 0.30),), bars=((0, 0.30),))
    assert ('d', True) not in edges2


def _quantized_boundary_jpeg(level: float) -> bytes:
    image = structured_scene(40, (180, 320))
    image[77:, :] = 24
    pattern = (structured_scene(140, (180, 320))[98:175, 8:154].astype(float) - 24) / 221
    image[98:175, 8:154] = 24 + np.rint(pattern * level).astype(np.uint8)
    return encode_jpeg(image, 94)


@pytest.mark.parametrize('level,expect_ref', [(0.0, False), (5.859375, False), (12.0, True), (72.0, True)])
def test_quantized_terminal_signature_boundary_validates_persisted_form_without_aborting_strategy_learn(
    level: float, expect_ref: bool,
):
    """build_terminal_screen validates the quantized signature so boundary candidates return None while persisted loaders stay strict."""
    jpeg = _quantized_boundary_jpeg(level)
    sig = view_signature(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR))
    encoded = _encode_signature(sig)
    pre_self = match_signature(sig, sig, max_shift=0)[0]
    post_self = match_signature(_decode_signature(encoded), _decode_signature(encoded), max_shift=0)[0]
    if level == 5.859375:
        # Confirm this exact boundary crosses 0.99 pre-quantization -> <0.99 post-quantization.
        assert pre_self >= 0.99 and post_self < 0.99

    if not expect_ref:
        # Persisted entrypoints must STILL strictly reject uninformative / sub-threshold signatures.
        with pytest.raises(ValueError):
            decode_terminal_signature(encoded)
        with pytest.raises(ValidationError):
            TerminalScreen(signature=encoded)
        with pytest.raises(ValidationError):
            Journal.model_validate(
                dict(application='d' * 64, latest=1, plan=None, reviews=[], references=[],
                     terminal_screens=[dict(signature=encoded)])
            )

    built = build_terminal_screen(jpeg, source_attempt=1)
    assert (built is not None) is expect_ref

    clip = _clip_with_jpegs([
        (5500, encode_jpeg(structured_scene(11, (180, 320)))),
        (5652, jpeg),
    ])
    ep = Episode((1280, 720), None, (), frozenset(), ['w', 'a', 's', 'd', 'space'])
    ep.clip = lambda *a, **kw: clip  # type: ignore[method-assign]
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    payload = _assessment_payload(
        outcome='defeat',
        evidence_frame=5652,
        terminal_evidence=dict(
            state='visible_defeat',
            source='displayed_frame',
            frame=5652,
            visible_fact='Frame 5652 shows the synthetic terminal screen.',
        ),
    )
    client._request_function = lambda **kw: json.dumps(payload)
    strategy = Strategy()
    strategy.learn(
        episode=ep, result=_fake_result(), assistance={}, options=LearningOptions(),
        goal='reach landmark', client=client, cancel=Event(),
    )
    assert strategy.number == 1 and len(strategy.lessons) == 1 and strategy.plan is not None
    assert len(strategy.terminal_screens) == int(expect_ref)
