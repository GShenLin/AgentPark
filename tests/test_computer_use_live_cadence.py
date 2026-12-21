from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
import base64
import cv2

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.fast_actor.vision_response import visual_content
from src.computer_use.realtime.drive_feedback import DriveFeedback
from src.computer_use.realtime.gauge import GaugeDetector, GaugeProgress, GaugeReading
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.panorama import Panorama
from src.computer_use.realtime.color_cues import ColorOnsets, CueEdge
from src.computer_use.realtime.drive import Drive, DriveScheduler, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_advisory import Strategy, finish_request


REGION = Box(x=0, y=0, width=24, height=24)
RULES = [dict(region=REGION, hue=hue, control=control, rise=.2, cooldown_ms=200)
         for hue, control in [(120, 'a'), (359, 'd')]]


def scheduler_fixture():
    clock, edges = [1.0], []
    device = SimpleNamespace(verify_reflex=lambda *args: True, check=lambda: None,
                             reflex_edge=lambda k, down: edges.append((k, down)))
    scope = SimpleNamespace(max_ms=None, area=REGION, controls=['a', 'w', 'd', 'mouse_left'])
    inputs = SimpleNamespace(dispatched=lambda *args: None)
    writer = DriveScheduler(device, inputs, 0., scope, clock=lambda: clock[0])

    def tick(t, cue=None, generation=1, gauge=None, *, levels=(), extra_edges=(), bars=(), icon_hit=None,
             status_revision=0, offset=None):
        clock[0] = t
        match = DriveMatch(score=1., x=0, y=0, scale=1., anchor_score=1.,
                           generation=generation, offset=offset, status_revision=status_revision, response_levels=levels, cue_levels=bars, icon_hit=icon_hit,
                           cue_edges=(() if cue is None else (CueEdge(cue),)) + extra_edges, gauge=gauge)
        signal = Signal(revision=1, seq=round(t*1000), captured=t, arrived=t, since=1., streak=2,
                        match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)
    return writer, edges, tick


def test_maintain_never_restarts_the_clock_or_accepts_replacement_input():
    assert Decision(kind='maintain', summary='continue').drive is None
    with pytest.raises(ValueError):
        Decision(kind='maintain', summary='continue', reserve_cues=True)
    d = Drive(view='pan', keys=['w'], keys_ms=7300, review_ms=6900)
    with pytest.raises(ValueError):
        Decision(kind='maintain', drive=d, summary='continue')
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, d
    tick(1.)
    assert writer.awaiting_feedback_frame(7.5)
    assert not writer.awaiting_feedback_frame(8.)
    tick(8.4)
    assert edges == [('w', True), ('w', False)]


def test_pulse_train_boundaries_and_interleaved_conflicts():
    taps = dict(control='w', at_ms=150, count=3, every_ms=200, duration_ms=100)
    combo = ActionChunk(steps=[taps, dict(control='s', at_ms=260, duration_ms=60)],
                        repeat=True, repeat_from_ms=350)
    assert combo.duration_ms == 650
    runner = ChunkRunner()
    runner.set_policy(combo, [], 0.)
    for ms, active in [(149, ''), (150, 'w'), (251, ''), (270, 's'), (351, 'w'),
                       (550, 'w'), (652, ''), (690, 'w')]:
        assert runner.active_controls(ms/1000)[0] == set(active)
    for control in ('w', 's'):
        with pytest.raises(ValueError, match='overlap|Overlapping'):
            ActionChunk(steps=[taps, dict(control=control, at_ms=552)])
    for invalid in (dict(count=2), dict(every_ms=180), dict(count=3, every_ms=100)):
        with pytest.raises(ValueError):
            ActionChunk(steps=[dict(control='a', **invalid)])


def test_next_review_can_overlap_timed_keys_but_keys_release_during_inference():
    writer, edges, tick = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=['w'], keys_ms=1100, review_ms=500))
    tick(1.)
    assert writer.awaiting_feedback_frame(1.49)
    assert not writer.awaiting_feedback_frame(1.51)
    tick(1.51)
    assert writer.review_snapshot()['keys_remaining_ms'] == 590
    tick(2.11)
    tick(2.8)
    assert edges == [('w', True), ('w', False)]
    assert not writer.held and not writer.state_snapshot()['arrived']
    assert Drive(view='pan', keys=['w'], keys_ms=1100).review_delay_ms == 1320
    with pytest.raises(ValueError):
        Drive(view='pan', keys=[], keys_ms=100)


@pytest.mark.parametrize('sign', [-1, 1])
def test_timed_pan_delivers_requested_total_even_with_variable_ticks_and_hitch(sign):
    writer, _, tick = scheduler_fixture()
    motion = []
    writer.device.relative = lambda x, y: motion.append((x, y))
    writer.pending = (1, Drive(view='pan', keys=[], yaw=sign*1000, pitch=-sign*500, pan_ms=459))
    for i in (0, 7, 23, 29, 50, 133, *range(153, 663, 20)):
        tick(1. + i/1000)
    assert sum(x for x, _ in motion) == sign*459
    assert sum(y for _, y in motion) == -sign*230
    assert max(abs(x) for x, _ in motion) <= 50
    assert max(abs(y) for _, y in motion) <= 25
    writer.pending = (2, Drive(view='pan', keys=[], yaw=sign*1000, pan_ms=40))
    tick(1.7, generation=2)
    tick(1.75, generation=2)
    assert motion[-1] == (sign*40, 0)


def test_color_onset_is_local_prioritized_and_bound_to_viewport():
    drive = Drive(view='pan', keys=[], cues=RULES)
    cues = ColorOnsets(drive.cues, 1.)
    image = np.zeros((48, 48, 3), np.uint8)
    image[24:] = (0, 255, 0)
    assert cues.observe(image) is None
    image[24:] = (0, 0, 255)
    assert cues.observe(image) is None
    image[:24, :24] = (0, 0, 255)
    assert cues.observe(image) == 1
    assert cues.observe(image) is None
    image[:24, :24] = (0, 255, 0)
    assert cues.observe(image) == 0
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(controls=['a'], area=REGION))
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(controls=['a', 'd'], area=Box(x=0, y=0, width=16, height=16)))
    props = live_tool(['w'])['parameters']['properties']['drive']['properties']
    assert props['cues']['items']['properties']['control']['enum'] == ['w']


def test_current_policy_only_reacts_once_and_releases_attack_before_response():
    writer, edges, tick = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=[], button='mouse_left', cues=RULES))
    tick(1.)
    tick(1.02, 0)
    assert edges == [('mouse_left', True), ('mouse_left', False), ('a', True)]
    tick(1.06, 0)
    tick(1.15)
    tick(1.25, 1)
    assert ('a', False) in edges and ('d', True) in edges
    assert [event['triggered'] for event in writer.chunks.cue_events] == [True, False, True]
    tick(1.4)
    tick(1.6, 0, generation=0)
    assert writer.chunks.reflex_triggers == 2
    writer.release()
    assert not writer.held


def test_reflex_chord_can_counter_and_is_revoked_by_a_new_policy():
    writer, edges, tick = scheduler_fixture()
    rule = dict(RULES[0], follow_up=[dict(control='w'), dict(control='mouse_left', at_ms=150)])
    drive = Drive(view='pan', keys=[], cues=[rule])
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(controls=['w', 'a'], area=REGION))
    drive.authorize(writer.scope)
    writer.pending = (1, drive)
    tick(1.)
    tick(1.02, 0)
    assert writer.down == {'a', 'w'}
    tick(1.14)
    assert not writer.down
    tick(1.18)
    assert writer.down == {'mouse_left'}
    writer.pending = (2, Drive(view='pan', keys=[]))
    tick(1.2, generation=2)
    assert not writer.down and not writer.chunks.reflex
    with pytest.raises(ValueError):
        Drive(view='pan', keys=[], cues=[dict(rule, follow_up=[dict(control='d')])])


def test_different_color_can_interrupt_another_cues_cooldown():
    writer, _, tick = scheduler_fixture()
    writer.pending = (1, Drive(view='pan', keys=[], cues=RULES))
    tick(1.)
    tick(1.02, 0)
    tick(1.08, 1)
    assert writer.down == {'d'} and writer.chunks.reflex_triggers == 2
    tick(1.10, 0)
    assert writer.down == {'d'} and writer.chunks.reflex_triggers == 2
    writer.release()


def test_reference_notes_reach_advisor_on_first_frame_without_blocking_or_credit():
    client = Strategy()
    advisor = ParallelAdvisor(client, share_image=True, progress=ProgressLedger(30), reference_notes='upper gate')
    args = dict(scope=(1,), goal='cross', steering=[], trace=[], live=True,
                images=[('view', 'image/jpeg', 'frame')], cancel=Event())
    assert not advisor.consult(**args)
    assert client.started.wait(2)
    assert 'upper gate' in client.calls[0]['prompt_text']
    finish_request(advisor)
    assert 'check totals' in advisor.consult(**args)
    stats = advisor.close()
    assert stats['reviews'][0]['source'] == 1 and stats['deliveries'][0]['decision'] == 2
    assert not stats['progress']['credited_count']


def test_history_resizing_preserves_current_and_comparison_endpoints():
    pixels = np.zeros((720, 1280, 3), dtype=np.uint8)
    data = base64.b64encode(cv2.imencode('.jpg', pixels)[1]).decode('ascii')
    images = [(name, 'image/jpeg', data) for name in ['OLDER landmark #1', 'BEFORE #2', 'AFTER #3']]
    content = visual_content('test', images, 'verify_effect')
    assert len(content[2]['image_url']) < len(data)
    for i in (4, 6):
        assert 'detail' not in content[i] and content[i]['image_url'].endswith(data)
    content = visual_content('test', images[1:], 'live_game')
    assert content[2]['detail'] == 'low' and content[4]['image_url'].endswith(data)
    movement = [('BEFORE movement #1', 'image/jpeg', data), images[-1]]
    content = visual_content('test', movement, 'verify_effect')
    assert content[2]['detail'] == 'low' and len(content[2]['image_url']) < len(data)
    assert 'detail' not in content[4] and content[4]['image_url'].endswith(data)


def test_receipts_preserve_actual_turns_and_held_controls():
    feedback = DriveFeedback()
    feedback.record(None, False, 250, 0)
    feedback.record(None, False, -50, 12)
    assert feedback.take({'w'}) == dict(dispatched=['move_relative', 'w'], relative_counts=(200, 12))
    assert feedback.take(set()) == dict(dispatched=[], relative_counts=(0, 0))


@pytest.mark.parametrize('step', [90, -75])
def test_survey_requires_independent_visual_returns(step):
    panorama = Panorama()
    views = np.random.default_rng(4).integers(0, 256, (3, 27, 48), dtype=np.uint8)
    for i in range(12):
        panorama.observe(views[0], i * step)
    assert panorama.estimate is None
    panorama.reset()
    for i, frame in enumerate([*views, *(255 - views), *views]):
        panorama.observe(frame, i * step)
        if i < 8:
            assert panorama.estimate is None
    assert panorama.estimate == 6 * abs(step) and panorama.samples == 3
    panorama.reset()
    assert panorama.estimate == 6 * abs(step)
    writer, _, _ = scheduler_fixture()
    writer.last_match = DriveMatch(1, 0, 0, 1, 1, 1, None, counts_per_revolution=panorama.estimate)
    assert writer.search_step == panorama.estimate / 4
    assert writer.review_snapshot()['counts_per_revolution'] == panorama.estimate


def test_reversing_is_not_a_completed_revolution():
    panorama = Panorama()
    views = np.random.default_rng(1).integers(0, 256, (3, 27, 48), dtype=np.uint8)
    for i, image in zip([0, 1, 2, 3, 4, 5, 4, 3, 2], [*views, *(255 - views), *views]):
        panorama.observe(image, i)
    assert panorama.estimate is None
    assert not Drive(view='pan', keys=['w'], yaw=900, observe_motion=True).survey
    assert Drive(view='pan', keys=[], yaw=900, observe_motion=True).survey


def gauge_entry():
    return Drive(view='pan', keys=['w'], keys_ms=1800, on_gauge=dict(
        region=REGION, action=dict(steps=[dict(control='mouse_left'), dict(control='a', at_ms=160)])))


def test_gauge_requires_absence_contiguity_confirmation_and_scoped_actions():
    drive = gauge_entry()
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(controls=['w', 'mouse_left'], area=REGION))
    on = np.full((24, 24, 3), 220, dtype=np.uint8)
    off = on.copy()
    off[:, ::4] = 0
    detector = GaugeDetector(drive.on_gauge, 1.)
    assert not detector.observe(on, 0.).entered
    assert not detector.observe(on, .02).entered
    assert detector.observe(off, .04).fill == .125
    assert not detector.observe(on, .06).entered
    assert not detector.observe(off, .08).entered
    assert not detector.observe(on, .1).entered
    assert detector.observe(on, .12) == GaugeReading(1., True, .1)
    assert detector.observe(off, .15).onset == .1


def test_progress_region_and_current_cue_indices_follow_live_policy_edits():
    writer, _, tick = scheduler_fixture()
    gauge = gauge_entry().on_gauge.model_copy(update=dict(depletion_step=.05))
    writer.pending = 1, Drive(view='pan', keys=[], on_gauge=gauge, cues=RULES)
    hit = GaugeReading(.93, True, 1.02)
    tick(1.)
    tick(1.04, gauge=hit)
    start = writer.review_snapshot()
    assert start['gauge_region'] == (0, 0, 24, 24)
    assert start['lowest_verified_fill'] == .93
    assert start['cue_sources'][0] == (0, 0, 24, 24, 120, 'area', 'rise', .2)
    writer.pending = 2, Drive(view='pan', keys=[], cues=RULES[::-1])
    tick(1.2, generation=2, gauge=hit)
    updated = writer.review_snapshot()
    assert updated['cue_sources'] == start['cue_sources'][::-1]
    assert updated['gauge_region'] == start['gauge_region']


def test_gauge_preempts_approach_invalidates_old_review_and_only_fires_once():
    writer, edges, tick = scheduler_fixture()
    original = writer.visual.review
    writer.pending = (1, gauge_entry())
    tick(1.)
    assert writer.held
    tick(1.04, generation=0, gauge=GaugeReading(1., True, 1.02))
    assert writer.down == {'w'} and not original.is_set()
    hit = GaugeReading(1., True, 1.06)
    tick(1.08, gauge=hit)
    assert original.is_set() and not writer.visual.review.is_set() and not writer.control_epoch.is_set()
    assert edges == [('w', True), ('w', False), ('mouse_left', True)]
    assert writer.review_snapshot()['gauge_triggered']
    tick(1.26, gauge=hit)
    assert writer.down == {'a'}
    tick(1.45, gauge=hit)
    assert not writer.held and writer.chunks.reflex_triggers == 1
    assert writer.stats()['gauge_events'][0]['response_ms'] == 20.


def test_gauge_loss_is_confirmed_after_transients_and_preserves_subsequent_policies():
    config = gauge_entry().on_gauge.model_copy(update=dict(release_on_loss_ms=180))
    detector = GaugeDetector(config, 1.)
    present = np.full((24, 24, 3), 230, np.uint8)
    blank = np.zeros_like(present)
    assert not detector.observe(blank, 1.).entered
    detector.observe(present, 1.02)
    onset = detector.observe(present, 1.04)
    assert onset.entered
    assert not detector.observe(blank, 1.1).lost
    assert not detector.observe(present, 1.2).lost
    assert not detector.observe(blank, 1.3).lost
    assert not detector.observe(blank, 1.45).lost
    loss = detector.observe(blank, 1.50)
    assert loss.lost
    # The writer might only see a later capture with a similar stripe.
    assert detector.observe(present, 1.55) is loss
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, gauge_entry().model_copy(update=dict(on_gauge=config))
    tick(1.)
    tick(1.04, gauge=onset)
    writer.pending = 2, Drive(view='pan', keys=['a'])
    tick(1.2, generation=2, gauge=onset)
    assert writer.down == {'a'}
    token = writer.control_epoch
    tick(1.5, generation=2, gauge=loss)
    assert writer.down == {'a'} and not token.is_set()
    assert writer.stats()['gauge_losses'][0]['effect'] == 'notice'
    assert writer.visual.history[-1]['kind'] == 'gauge_lost'
    assert edges[-1] == ('a', True)
    writer.pending = 3, Drive(view='pan', keys=['w'])
    tick(1.7, generation=3, gauge=loss)
    assert writer.down == {'w'} and len(writer.stats()['gauge_losses']) == 1


def test_color_loss_needs_observed_decrease_and_conflicts_with_rise():
    cue = dict(region=REGION, hue=60, fall=.3, control='a')
    with pytest.raises(ValueError):
        Drive(view='pan', keys=[], cues=[dict(cue, rise=.1)])
    rules = ColorOnsets(Drive(view='pan', keys=[], cues=[cue]).cues, 1.)
    frame = np.zeros((24, 24, 3), np.uint8)
    assert rules.observe(frame) is None
    frame[:] = (0, 255, 255)
    assert rules.observe(frame) is None
    frame[:, 20:] = 0
    assert rules.observe(frame) is None
    frame[:, 6:] = 0
    assert rules.observe(frame) == 0
    assert rules.observe(frame) is None


def test_repeating_combo_does_not_replay_opening_action():
    steps = [dict(control='a'), dict(control='mouse_left', at_ms=250)]
    runner = ChunkRunner()
    runner.set_policy(ActionChunk(steps=steps, repeat=True, repeat_from_ms=250, interval_ms=700), [], 1.)
    assert runner.active_controls(1.01)[0] == {'a'}
    for now in [1.26, 1.71, 2.16]:
        assert runner.active_controls(now)[0] == {'mouse_left'}
    with pytest.raises(ValueError):
        ActionChunk(steps=steps, repeat=True, repeat_from_ms=60)
    with pytest.raises(ValueError):
        ActionChunk(steps=[dict(control='a', duration_ms=450), dict(control='d', at_ms=250)],
                    repeat=True, repeat_from_ms=250)


def test_recovery_can_restart_a_charge_without_repeating_the_intro():
    writer, edges, tick = scheduler_fixture()
    steps = [dict(control='a'), dict(control='w', at_ms=250, duration_ms=1500)]
    cue = dict(region=REGION, hue=140, rise=.3, control='d', hold_ms=200, restart_loop=True)
    writer.pending = 1, Drive(view='pan', keys=[], cues=[cue],
        chunk=dict(steps=steps, repeat=True, repeat_from_ms=250, interval_ms=3000))
    tick(1.)
    tick(1.3)
    tick(2.6, cue=0)
    tick(2.81)
    tick(3.5)
    assert writer.down == {'w'}
    assert edges == [('a', True), ('a', False), ('w', True), ('w', False),
                     ('d', True), ('d', False), ('w', True)]


def test_local_recovery_releases_all_base_controls_without_blocking_future_reviews():
    writer, edges, tick = scheduler_fixture()
    cue = dict(region=REGION, hue=140, rise=.3, control='d', hold_ms=80, recovery_ms=360)
    writer.pending = 1, Drive(view='pan', keys=['w'], cues=[cue], button='mouse_left')
    tick(1.)
    tick(1.05, cue=0)
    assert writer.down == {'d'}
    tick(1.15)
    tick(1.47)
    assert not writer.held and writer.chunks.reflex
    tick(1.50)
    assert writer.down == {'w', 'mouse_left'}
    assert writer.chunks.chunks_completed == 1


def test_only_sustained_new_lows_match_after_input_and_never_after_deadline():
    cfg = gauge_entry().on_gauge.model_copy(update=dict(depletion_step=.05))
    meter = GaugeProgress(cfg, 1.)
    clock = [0.]
    ledger = ProgressLedger(30, clock=lambda: clock[0])
    def step(at, fill):
        return meter.update(GaugeReading(fill or 0., True, 0., fill), int(100 * at), at)
    assert step(1., .8) is None and step(1.4, .8) is None
    meter.controls.add('mouse_left')
    assert step(2., .6) is None and step(2.1, None) is None
    assert step(2.5, .8) is None and step(2.61, .8) is None
    evidence = step(2.76, .5)
    assert evidence['after'] == .8
    meter.controls.add('mouse_left')
    assert step(2.9, 1.) is None and step(3.4, .8) is None and step(4., .8) is None
    clock[0] = 25.
    ledger.record_depletion(evidence)
    clock[0] = 36.
    assert not ledger.is_set()
    clock[0] = 56.
    ledger.record_depletion(dict(evidence, after=.3))
    assert ledger.is_set() and ledger.report()['credited_count'] == 1
