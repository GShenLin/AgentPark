"""Standalone regressions for state typing, parent_key contract, explicit-null bounds, and role-field contradictions."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import trial_primary_press_count, trial_primary_yield_counts
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss

PARENT_KEY = 'b' * 32


def _proposal(ev: ImpactEvidence, anchor: int) -> TimingProposal:
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), [dict(anchor=anchor, lead_ms=420)]))


def _run_case(*, swap: bool = False, chord: bool = False, fallback: bool = False,
              remove: tuple[str, ...] = (), mutate: dict | None = None):
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    controls = ('q', 'e', 'f', 'j', 'k')
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: None,
    )
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None, player=None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    ep = Episode((1280, 720), None, (), frozenset(), set(controls))
    sh = ep.short
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=sh)

    def tick(ms: int, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    plan = GuardPlan(
        control='j', companion='f' if chord else None, hold_ms=300, earliest_ms=160, latest_ms=60,
        fallback=GuardFallback(control='k', companion='q', hold_ms=180),
    )
    current = GuardPlan(control='e', hold_ms=60, earliest_ms=350, latest_ms=250) if swap else plan
    sh.publish(1, None, guard=plan, captured_ms=990)
    writer.pending = 1, Drive(view='pan', keys=[])
    tick(1000, 1)
    tick(1060, 1)

    parent_win = ResponseWindow(control=plan.control, companion=plan.companion, hold_ms=300, earliest_ms=160, latest_ms=60)
    parent = _proposal(ImpactEvidence(key=PARENT_KEY, response=parent_win, before=0.9, after=0.8, reaction_ms=18), 400)
    fc = Forecast(None, 1080, 1080, 1300, 0.91, 1.0, False, source='impact', subject=1, impact_key=PARENT_KEY)
    sh.offer_contact(fc, parent, 1, 1.08, writer.control_epoch)
    if swap:
        sh.apply_tactical_guard(current, frame=1100)
    if fallback:
        sh.state_reading = writer.control_epoch, 1.18, frozenset({'j'})
    tick(1191, 1)
    if swap:
        sh.publish(2, None, guard=current, captured_ms=1200)
        writer.pending = 2, Drive(view='pan', keys=[])
    for ms in (1220, 1260, 1300, 1330):
        tick(ms, 2 if swap else 1)
    assert [(e.ms, e.key, e.down) for e in ep.edges] == physical

    trial, = sh.history
    for field in remove:
        trial.pop(field, None)
    if mutate:
        trial.update(mutate)

    sample = NS(segment=1, frame=1330, ms=1330, loss=Loss(1300, 1300, 1330, 0.8, 0.65))
    ep.frames.extend([NS(segment=1, ms=900, loss=None), sample])
    ep.ages.append(18)
    trace = PlayerTimeline(list(controls))
    trace.sample(dict(available=True, events=[]), 1330)
    ep.player_trace = trace

    ev = capture_intervention(ep, sample, sh.guard)
    prop = _proposal(ev, 1010)
    left = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
    right = Study(frame=1300, at_ms=1300, timing=prop, tested=1, passes=1, candidates=[])
    reader = MoveClock([])
    reader._subject_scores(1330, 1330, 1, (), [left])
    assert PARENT_KEY in reader.proposals
    reader._subject_scores(1330, 1330, 1, (), [left, right])
    return ev, prop, (PARENT_KEY not in reader.proposals)


@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize('bad_state', [[], {}, 123, True])
def test_unhashable_or_non_string_state_never_raises_or_supersedes(swap, bad_state):
    ev, _, replaced = _run_case(swap=swap, mutate={'state': bad_state})
    assert ev.predicted_frame is None and ev.parent_key is None and not replaced
    if not swap:
        assert ev.press_lead_ms == 109 and ev.release_lead_ms is None


def test_unhashable_state_without_bounds_and_stateless_partial_record():
    ev, _, replaced = _run_case(swap=False, remove=('earliest_ms', 'latest_ms'), mutate={'state': []})
    assert ev.press_lead_ms == 109 and ev.predicted_frame is None and ev.parent_key is None and not replaced

    # Stateless (state=None) legacy/partial record still retains descriptive prediction without superseding.
    ev_none, _, rep_none = _run_case(swap=False, remove=('earliest_ms', 'latest_ms'), mutate={'state': None})
    assert ev_none.press_lead_ms == 109 and ev_none.predicted_frame == 1080 and ev_none.parent_key is None and not rep_none


@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize('bad_key', ['not-an-impact-key', 'z' * 32, 'A' * 32, True, 42, []])
def test_invalid_parent_key_preserves_edge_and_description_without_validation_error(swap, bad_key):
    ev, prop, replaced = _run_case(swap=swap, mutate={'impact_key': bad_key})
    assert ev.press_lead_ms == 109 and ev.release_lead_ms is None
    assert (ev.predicted_frame, ev.predicted_error_ms, ev.previous_request_ms) == (1080, 0, 110)
    assert ev.parent_key is None and not replaced and prop.finding == 'overlap_with_drop'


def test_explicit_null_bounds_conflict_while_absent_bounds_legacy_records_pass():
    for remove, mutate in (
        ((), {'earliest_ms': None, 'latest_ms': None}),
        (('latest_ms',), {'earliest_ms': None}),
        (('earliest_ms',), {'latest_ms': None}),
        (('earliest_ms', 'latest_ms'), {'hold_ms': None}),
    ):
        ev, prop, replaced = _run_case(swap=False, remove=remove, mutate=mutate)
        assert ev.press_lead_ms == 109 and ev.release_lead_ms is None
        assert (ev.predicted_frame, ev.predicted_error_ms, ev.previous_request_ms) == (1080, 0, 110)
        assert ev.overlap and ev.parent_key is None and prop.finding == 'shared_or_confounded' and not replaced

    # Legacy records completely lacking bounds and role fields still pass and supersede.
    for kw in (
        dict(remove=('earliest_ms', 'latest_ms')),
        dict(chord=True, remove=('earliest_ms', 'latest_ms')),
        dict(remove=('earliest_ms', 'latest_ms', 'primary_presses', 'primary_yielded', 'primary_beats')),
    ):
        ev_ok, prop_ok, rep_ok = _run_case(swap=False, **kw)
        assert ev_ok.press_lead_ms == 109 and not ev_ok.overlap and ev_ok.parent_key == PARENT_KEY
        assert prop_ok.finding == 'overlap_with_drop' and rep_ok


@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize('name, patch', [
    ('empty_primary_presses', {'primary_presses': {}}),
    ('overcount_primary_presses', {'primary_presses': {'j': 2}}),
    ('bool_primary_presses', {'primary_presses': {'j': True}}),
    ('other_primary_only', {'primary_presses': {'e': 1}}),
    ('companion_only_primary_presses', {'primary_presses': {'f': 1}}),
    ('beat_1_only_primary_beats', {'primary_beats': [1]}),
    ('bool_zero_primary_beats', {'primary_beats': [False]}),
    ('primary_yield_beat0', {'primary_yielded': [{'beat': 0, 'control': 'j', 'reason': 'occupied'}]}),
    ('malformed_primary_yielded', {'primary_yielded': 'occupied'}),
])
def test_declared_role_contradictions_keep_edge_and_block_supersession(swap, name, patch):
    if name in ('empty_primary_presses', 'overcount_primary_presses', 'bool_primary_presses'):
        assert trial_primary_press_count(dict(control='j', companion=None, presses={'j': 1}, **patch)) == 0
    if name == 'primary_yield_beat0':
        assert trial_primary_yield_counts(dict(control='j', companion=None, presses={'j': 1}, **patch)) == {'occupied': 1}
    ev, prop, replaced = _run_case(swap=swap, mutate=patch)
    assert ev.press_lead_ms == 109 and ev.release_lead_ms is None, name
    assert ev.overlap and ev.parent_key is None and prop.finding == 'shared_or_confounded' and not replaced, name


def test_fallback_chord_companion_cannot_corroborate_primary_role_and_valid_roles_pass():
    ev_bad, prop_bad, rep_bad = _run_case(swap=True, fallback=True, mutate={'primary_presses': {'q': 1}})
    assert ev_bad.response.control == 'k' and ev_bad.response.companion == 'q' and ev_bad.press_lead_ms == 109
    assert ev_bad.overlap and ev_bad.parent_key is None and prop_bad.finding == 'shared_or_confounded' and not rep_bad

    # Valid fallback and valid old_roles_absent both pass regardless of confirmation swap.
    for swap in (False, True):
        ev_fb, prop_fb, rep_fb = _run_case(swap=swap, fallback=True)
        assert ev_fb.press_lead_ms == 109 and not ev_fb.overlap and prop_fb.finding == 'overlap_with_drop' and rep_fb
        ev_old, prop_old, rep_old = _run_case(
            swap=swap, remove=('primary_presses', 'primary_yielded', 'primary_beats'),
        )
        assert ev_old.press_lead_ms == 109 and not ev_old.overlap and prop_old.finding == 'overlap_with_drop' and rep_old
