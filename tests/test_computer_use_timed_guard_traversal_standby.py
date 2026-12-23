"""Regressions for empty-field traversal standby guard gating vs pre-combat readiness and real combat."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeReading
from src.computer_use.fast_actor.learning.guard_observation import is_unconfirmed_traversal_standby
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Prefix
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_live_cadence import scheduler_fixture


def _guard(control: str = 'mouse_right') -> GuardPlan:
    return GuardPlan(control=control, hold_ms=110, earliest_ms=260, latest_ms=80, interrupt=False)


def _move(number: int = 89, *, validated: bool = False) -> Move:
    return Move(
        number=number,
        name='sweep',
        prefixes=[Prefix(source='synthetic', width=4, height=4, lead_ms=320, threshold=0.5,
                         verified=validated, features='00' * 64)],
        residuals=[-20] if validated else [],
        recent_outcomes=[True] if validated else [],
    )


def _proposal(key: str = '4b4bd235855741a2ba7c3ccc9b7edd36') -> TimingProposal:
    return TimingProposal(
        evidence=ImpactEvidence(
            key=key,
            response=ResponseWindow(control='mouse_right', companion=None, hold_ms=110, earliest_ms=260, latest_ms=80),
            before=0.85, after=0.725, reaction_ms=49,
        ),
        finding='overlap_with_drop', anchor_frame=100, observed_horizon_ms=233,
        target_lead_ms=106, after_anchor_ms=127, next_test='vary_lead',
    )


def _base_standby_kwargs() -> dict:
    return dict(
        resource_configured=True,
        resource_visible=False,
        combat_observation_established=False,
        measuring=False,
        measured_guard=False,
        loss_detected=False,
    )


def test_is_unconfirmed_traversal_standby_truth_table():
    """Empty metered open traversal enters standby; any combat confirmation or unmetered setup stays active."""
    travel_w = Drive(view='pan', keys=['w'], travel=True, aim_x=625)
    assert is_unconfirmed_traversal_standby(travel_w, **_base_standby_kwargs()) is True

    # Pre-armed boss approach with on_gauge before onset is still unconfirmed standby until gauge triggers.
    pre_gauge = Drive(
        view='pan', keys=['w'], travel=True,
        on_gauge=dict(
            region=Box(x=100, y=10, width=200, height=14),
            action=ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=120)]),
        ),
    )
    assert is_unconfirmed_traversal_standby(pre_gauge, **_base_standby_kwargs()) is True

    # Unmetered games and non-travel policies must never be gated.
    assert is_unconfirmed_traversal_standby(travel_w, **{**_base_standby_kwargs(), 'resource_configured': False}) is False
    assert is_unconfirmed_traversal_standby(None, **_base_standby_kwargs()) is False
    assert is_unconfirmed_traversal_standby(Drive(view='pan', keys=[], travel=False), **_base_standby_kwargs()) is False

    # Explicit active engagement on the drive disables standby immediately.
    assert is_unconfirmed_traversal_standby(
        Drive(view='pan', keys=['w'], travel=True, button='mouse_left'), **_base_standby_kwargs(),
    ) is False
    assert is_unconfirmed_traversal_standby(
        Drive(
            view='pan', keys=['w'], travel=True,
            cues=[dict(
                region=Box(x=10, y=10, width=40, height=40),
                hue=10,
                rise=0.2,
                control='mouse_right',
                hold_ms=120,
            )],
        ),
        **_base_standby_kwargs(),
    ) is False
    assert is_unconfirmed_traversal_standby(
        Drive(view='track', keys=['w'], travel=True, target=Box(x=20, y=20, width=24, height=24)),
        **_base_standby_kwargs(),
    ) is False

    # Every independent combat confirmation flag disables standby immediately.
    for flag in ('resource_visible', 'combat_observation_established', 'measuring', 'measured_guard', 'loss_detected'):
        assert is_unconfirmed_traversal_standby(travel_w, **{**_base_standby_kwargs(), flag: True}) is False, flag


def test_short_horizon_offer_contact_standby_blocks_speculative_and_preserves_validated_and_permissions():
    """speculative_allowed=False holds unvalidated matches in standby_unconfirmed while validated moves still schedule."""
    controls = ('w', 'mouse_right')
    short = ShortHorizon(frozenset(), controls, lambda *a, **kw: None)
    epoch = Event()
    plan = _guard('mouse_right')
    short.publish(5, None, guard=plan, allow_experiment=True, combat_active=True)

    unval_move = _move(89, validated=False)
    val_move = _move(90, validated=True)
    prop = _proposal()

    # 1) Unvalidated move & impact proposal stay in standby_unconfirmed without clearing short.guard.
    fc_unval = Forecast(89, 1996, 33922, 34272, 0.2855, 1.0, False, source='prefix', aligned_subject=136)
    short.offer_contact(fc_unval, unval_move, 5, 33.922, epoch, age_ms=37, speculative_allowed=False)
    assert short.appointment is None
    assert short.guard == plan
    assert short.opportunities[-1]['status'] == 'standby_unconfirmed'
    assert short.opportunities[-1]['plan_source'] == 'guard'
    assert short.opportunities[-1]['control'] == 'mouse_right'

    fc_imp = Forecast(None, 2085, 35422, 35715, 0.2663, 1.4, False, source='impact', subject=146, impact_key=prop.evidence.key)
    short.offer_contact(fc_imp, prop, 5, 35.422, epoch, age_ms=19, speculative_allowed=False)
    assert short.appointment is None
    assert short.opportunities[-1]['status'] == 'standby_unconfirmed'
    assert short.opportunities[-1]['impact_key'] == prop.evidence.key

    # 2) Validated move STILL schedules even while speculative_allowed=False.
    fc_val = Forecast(90, 2100, 35600, 35920, 0.72, 1.0, True, source='prefix')
    short.offer_contact(fc_val, val_move, 5, 35.600, epoch, age_ms=10, speculative_allowed=False)
    assert short.appointment is not None and short.appointment.forecast.move == 90
    assert short.opportunities[-1]['status'] == 'scheduled'

    # 3) Existing authorization boundaries remain strictly enforced.
    with pytest.raises(ComputerUseError):
        short.publish(6, None, guard=_guard('ctrl'))


class _LiveStandbyHarness:
    """Real Episode.observe + DriveScheduler + Meter + injected MoveClock forecasts without sleeping."""

    def __init__(self, *, metered: bool = True, player_held: set[str] | None = None):
        self.controls = ['w', 'a', 's', 'd', 'mouse_left', 'mouse_right', 'move_relative']
        self.ep = Episode((320, 160), make_meter() if metered else None, (), frozenset(), self.controls)
        self.move = _move(89, validated=False)
        self.ep.clock.moves[89] = self.move
        self.prop = _proposal()
        self.ep.clock.proposals[self.prop.evidence.key] = self.prop
        self.pending_forecasts: dict[int, Forecast] = {}
        self.observed_experimenting: dict[int, bool] = {}

        orig_observe = self.ep.clock.observe

        def patched_observe(frame, ms, segment, bgr, subjects=(), studies=()):
            self.observed_experimenting[frame] = self.ep.clock.experimenting
            if frame in self.pending_forecasts:
                return self.pending_forecasts.pop(frame)
            return orig_observe(frame, ms, segment, bgr, subjects, studies)

        self.ep.clock.observe = patched_observe

        self.writer, self.edges, _ = scheduler_fixture()
        self.writer.device.relative = lambda dx, dy: None
        self.writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=320, height=160), controls=self.controls)
        self.writer.short = self.ep.short
        self.relinquished: list[str] = []
        if player_held is not None:
            player = NS(shared_state=lambda: (1, set(player_held)))
            self.writer.partner = CooperativePlay(NS(player=player), self.controls)
            self.writer.device.relinquish_reflex = lambda key: self.relinquished.append(key)
            self.writer.inputs.relinquish = lambda held: None

        self.base = perf_counter()
        self.writer.origin = self.base
        self.engine = NS(
            condition=Condition(), cancel=Event(), latest_frame=None, signal=None,
            scheduler=self.writer, origin=self.base,
        )
        self.detector = NS(viewport=lambda px: px, prompt_viewport=lambda px: px, panorama=NS(estimate=None))
        self.worker = Thread(target=self.ep.observe, args=(self.engine, self.detector), daemon=True)
        self.worker.start()

    def publish(self, gen: int, drive: Drive, *, guard: GuardPlan | None, standby: GuardPlan | None = None,
                measuring: bool = False):
        with self.engine.condition:
            if standby is not None:
                self.ep.short.standby_guard = standby
            self.ep.short.publish(
                gen, None, guard=guard, allow_experiment=bool(guard or measuring),
                measuring=measuring, combat_active=bool(guard or measuring),
            )
            self.writer.pending = (gen, drive)
            self.writer.pending_source = (gen * 100, bool(guard or measuring))

    def step(self, seq: int, ms: int, *, level: float | None, obscured: bool = False,
             forecast: Forecast | None = None, wait_sample: bool = True,
             gauge: GaugeReading | None = None, tick_first: bool = True):
        if forecast is not None:
            self.pending_forecasts[seq] = forecast
        ts = self.base + ms / 1000.0
        img = meter_frame(level, obscured=obscured)
        with self.engine.condition:
            self.writer.clock = lambda: ts
            gen = self.ep.short.generation
            sig = Signal(
                revision=1, seq=seq, captured=ts, arrived=ts, since=self.base, streak=2, controls=(),
                match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen,
                                 offset=None, gauge=gauge),
            )
            if tick_first:
                self.writer.tick(sig, 1, Tuning(), lambda: False)
            self.engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
            self.engine.signal = sig
            self.engine.condition.notify_all()
        if wait_sample:
            deadline = perf_counter() + 3.0
            while perf_counter() < deadline:
                with self.engine.condition:
                    if self.ep.latest is not None and self.ep.latest.sample.frame == seq:
                        return self.ep.latest
                Event().wait(0.001)
            raise AssertionError(f'Timed out waiting for sample frame {seq}')
        return None

    def tick_only(self, seq: int, ms: int):
        ts = self.base + ms / 1000.0
        with self.engine.condition:
            self.writer.clock = lambda: ts
            gen = self.ep.short.generation
            sig = Signal(
                revision=1, seq=seq, captured=ts, arrived=ts, since=self.base, streak=2, controls=(),
                match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
            )
            self.writer.tick(sig, 1, Tuning(), lambda: False)

    def close(self):
        self.engine.cancel.set()
        with self.engine.condition:
            self.engine.condition.notify_all()
        self.worker.join(3.0)
        assert not self.worker.is_alive()


def test_r220_p5_empty_traversal_suppresses_false_guard_and_wakes_immediately_on_combat_entry():
    """Mirror R220 P5: empty stairs with pre-armed mouse_right never fires; HUD appearance wakes it immediately."""
    h = _LiveStandbyHarness(metered=True)
    plan = _guard('mouse_right')
    try:
        # Pol 5: pure open traversal with pre-armed guard (pre-combat readiness) and absent calibrated HUD.
        h.publish(5, Drive(view='pan', keys=['w'], travel=True, aim_x=625), guard=plan, standby=plan)
        h.step(1954, 1000, level=None)
        assert h.writer.down == {'w'}
        assert h.observed_experimenting[1954] is False

        # Unvalidated move + impact forecasts on empty stairs stay in standby_unconfirmed; w stays continuously held.
        fc_move = Forecast(89, 1996, 1100, 1450, 0.2855, 1.0, False, source='prefix', aligned_subject=136)
        h.step(1996, 1100, level=None, forecast=fc_move)
        fc_imp = Forecast(None, 2085, 1200, 1493, 0.2663, 1.4, False,
                          source='impact', subject=146, impact_key=h.prop.evidence.key)
        h.step(2085, 1200, level=None, forecast=fc_imp)
        for t in (1280, 1340, 1400, 1500):
            h.tick_only(2086, t)

        assert h.observed_experimenting[1996] is False and h.observed_experimenting[2085] is False
        assert [o['status'] for o in h.ep.short.opportunities] == ['standby_unconfirmed', 'standby_unconfirmed']
        assert h.ep.short.appointment is None
        assert h.ep.short.guard == plan  # Pre-combat readiness preserved!
        assert ('mouse_right', True) not in h.edges
        assert ('w', False) not in h.edges and h.writer.down == {'w'}

        # Combat entry on the VERY SAME policy: calibrated HUD appears (level=0.95) -> wakes immediately!
        h.ep.clock.next_probe = 999999
        fc_real = Forecast(89, 2200, 1600, 1920, 0.42, 1.0, False, source='prefix')
        h.step(2200, 1600, level=0.95, forecast=fc_real)
        assert h.observed_experimenting[2200] is True
        assert h.ep.clock.next_probe == 0
        assert h.ep.short.opportunities[-1]['status'] == 'scheduled'
        assert h.ep.short.appointment is not None

        due_ms = round((h.ep.short.appointment.due - h.base) * 1000)
        h.tick_only(2201, due_ms + 2)
        assert ('mouse_right', True) in h.edges
    finally:
        h.close()


@pytest.mark.parametrize('wake_mode', ['measuring_gauge', 'damage_loss', 'active_drive_button', 'transient_flicker'])
def test_pre_armed_guard_preserves_all_real_combat_wake_and_continuation_paths(wake_mode: str):
    """Verify gauge onset, confirmed damage, explicit combat drive, and combat flicker all dispatch timed_guard."""
    h = _LiveStandbyHarness(metered=True)
    plan = _guard('mouse_right')
    try:
        travel = Drive(view='pan', keys=['w'], travel=True)
        h.publish(1, travel, guard=plan, standby=plan)

        if wake_mode == 'measuring_gauge':
            h.step(10, 1000, level=None)
            with h.engine.condition:
                h.ep.short.entered(11, measuring=True)
            fc = Forecast(89, 12, 1100, 1420, 0.5, 1.0, False, source='prefix')
            h.step(12, 1100, level=None, forecast=fc)
        elif wake_mode == 'damage_loss':
            # Visible baseline then sharp confirmed HP drop while still on travel=True.
            h.step(10, 1000, level=0.95)
            h.step(11, 1060, level=0.95)
            h.step(12, 1120, level=0.60)
            fc = Forecast(89, 13, 1180, 1500, 0.5, 1.0, False, source='prefix')
            h.step(13, 1180, level=None, forecast=fc)
        elif wake_mode == 'active_drive_button':
            h.publish(2, Drive(view='pan', keys=['w'], travel=True, button='mouse_left'), guard=plan, standby=plan)
            fc = Forecast(89, 12, 1100, 1420, 0.5, 1.0, False, source='prefix')
            h.step(12, 1100, level=None, forecast=fc)
        else:
            # Establish combat observation (>=3 visible frames, >=100ms), then retreat travel=True across 1-frame flicker.
            for idx, ms in enumerate((1000, 1060, 1120), start=10):
                h.step(idx, ms, level=0.90)
            h.publish(2, Drive(view='pan', keys=['s'], travel=True), guard=plan, standby=plan)
            fc = Forecast(89, 14, 1180, 1500, 0.5, 1.0, False, source='prefix')
            h.step(14, 1180, level=None, forecast=fc)

        assert h.ep.short.opportunities[-1]['status'] == 'scheduled'
        assert h.ep.short.appointment is not None
        due_ms = round((h.ep.short.appointment.due - h.base) * 1000)
        h.tick_only(50, due_ms + 2)
        assert ('mouse_right', True) in h.edges
    finally:
        h.close()


@pytest.mark.parametrize('release_armed', [False, True])
def test_pending_travel_only_inherits_measurement_kept_by_scheduler(release_armed):
    """The observer may see the new generation before the writer arms its gauge."""
    h = _LiveStandbyHarness()
    try:
        plan = _guard()
        drive = Drive(view='pan', keys=['w'], travel=True, on_gauge=dict(
            region=Box(x=0, y=0, width=40, height=12), depletion_step=0.05,
            release_on_loss_ms=100 if release_armed else None,
            action=ActionChunk(steps=[ChunkAction(control='a', duration_ms=50)]),
        ))
        h.publish(1, drive, guard=plan)
        h.step(10, 1000, level=None, gauge=GaugeReading(0.9, True, 0.8, 0.9))
        assert h.writer.reactions.meters and h.ep.short.measured_guard
        h.publish(2, drive, guard=plan, measuring=True)
        for seq, tick_first in ((11, False), (12, True)):
            ms = seq * 100
            forecast = Forecast(89, seq, ms, ms + 320, 0.5, 1.0, False, source='prefix')
            h.step(seq, ms, level=None, forecast=forecast, tick_first=tick_first)
            assert h.observed_experimenting[seq] is release_armed
            assert (h.ep.short.appointment is not None) is release_armed
            if not release_armed:
                assert h.ep.short.opportunities[-1]['status'] == 'standby_unconfirmed'
        assert bool(h.writer.reactions.meters) is release_armed
        assert h.ep.short.guard == plan
    finally:
        h.close()


def test_player_takeover_and_combat_retirement_remain_intact_with_traversal_standby():
    """Player co-play takeover never releases player keys; observation retirement clears standby guard cleanly."""
    player_held: set[str] = set()
    h = _LiveStandbyHarness(metered=True, player_held=player_held)
    plan = _guard('mouse_right')
    try:
        h.publish(1, Drive(view='pan', keys=['w'], travel=True), guard=plan, standby=plan)
        # Enter confirmed combat (HUD visible) and schedule real guard while player takes over mouse_right.
        h.step(10, 1000, level=0.90)
        player_held.add('mouse_right')
        fc = Forecast(89, 12, 1100, 1420, 0.5, 1.0, False, source='prefix')
        h.step(12, 1100, level=0.90, forecast=fc)
        assert h.ep.short.appointment is not None
        due_ms = round((h.ep.short.appointment.due - h.base) * 1000)
        h.tick_only(13, due_ms + 2)
        assert ('mouse_right', False) not in h.edges

        # Combat retirement clears guard, combat_active, and pending appointment.
        with h.engine.condition:
            h.ep.short.retire_combat_observation(1)
        assert h.ep.short.guard is None and h.ep.short.combat_active is False and h.ep.short.appointment is None
    finally:
        h.close()
