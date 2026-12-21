"""Retain the old release and progress monitor while a later rule waits for entry."""
import numpy as np

from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeDetector, GaugeTrigger
from src.computer_use.realtime.gauge_session import GaugeSession
from src.computer_use.realtime.policy import Box
from tests.test_computer_use_live_cadence import scheduler_fixture


def scene(width=0, other=0):
    bgr = np.zeros((55, 100, 3), np.uint8)
    bgr[3:6, :width] = 235
    bgr[31:34, :other] = 235
    return bgr


def bar(top=0, control='mouse_left'):
    return GaugeTrigger(region=Box(x=0, y=top, width=100, height=16), release_on_loss_ms=150,
                        stable_ms=120, depletion_step=.03, action=dict(steps=[dict(control=control, duration_ms=800)]))


def example(next_config):
    writer, edges, tick = scheduler_fixture()
    original = bar()
    first = GaugeDetector(original, 1., review_bgr=scene())
    session = GaugeSession()
    writer.pending = 1, Drive(view='pan', keys=[], on_gauge=original)
    for t in (1., 1.02):
        tick(t, gauge=session.observe(scene(95), t, 1, first))
    assert edges == [('mouse_left', True)]
    current = GaugeDetector(next_config, 1., review_bgr=scene(92))
    writer.pending = 2, Drive(view='pan', keys=['w'], on_gauge=next_config)

    def at(t, width, other=0):
        reading = session.observe(scene(width, other), t, 2, current)
        tick(t, generation=2, gauge=reading)
        return reading

    return writer, edges, session, current, at


def test_rearming_does_not_cancel_existing_release_or_replay_the_opener():
    writer, edges, session, current, at = example(bar())
    reading = at(1.05, 86)
    assert reading.pending_entry and session.visible(reading)
    assert writer.review_snapshot()['monitoring_previous_goal']
    at(1.19, 83)
    assert len(writer.stats()['verified_depletion']) == 1
    assert len(writer.stats()['gauge_events']) == 1
    assert edges[-1] == ('w', True)
    before = writer.control_epoch
    at(1.21, 0)
    assert session.observe(scene(), 1.4, 2, current).lost
    assert at(1.45, 98).lost
    assert not before.is_set() and writer.down == {'w'} and not writer.interrupts
    assert writer.review_snapshot()['previous_gauge_loss']['effect'] == 'notice'
    assert not session.visible(reading) and session.observe(scene(99), 1.5, 3, None) is None
    assert edges.count(('mouse_left', True)) == 1


def test_prior_loss_does_not_freeze_a_pending_entry_in_the_same_generation():
    writer, edges, session, current, at = example(bar(28, 'a'))
    at(1.06, 81)
    at(1.1, 0)
    assert at(1.3, 0).lost
    assert at(1.4, 0, 98).lost
    assert writer.down == {'w'}
    reading = at(1.45, 0, 99)
    assert reading.entered and not reading.lost and session.active is current
    assert writer.down == {'a'} and edges.count(('a', True)) == 1
    assert len(writer.chunks.gauge_losses) == 1 and not writer.control_epoch.is_set()


def test_confirmed_new_target_replaces_old_measurement_without_releasing_new_action():
    writer, edges, session, current, at = example(bar(28, 'a'))
    assert at(1.06, 81, 96).pending_entry
    assert not at(1.09, 81, 96).pending_entry
    assert edges[-1] == ('a', True)
    at(1.15, 0, 83)
    at(1.34, 0, 80)
    assert len(writer.stats()['gauge_events']) == 2 and not writer.stats()['gauge_losses']
    assert writer.review_snapshot()['gauge_region'] == (0, 28, 100, 16)
    assert session.active is current
    at(1.38, 0, 0)
    at(1.57, 0, 0)
    assert len(writer.stats()['gauge_losses']) == 1 and not writer.held


def test_unconfirmed_detector_cannot_linger_when_a_plain_drive_takes_over():
    session = GaugeSession()
    candidate = GaugeDetector(bar(), 1., review_bgr=scene())
    assert not session.observe(scene(90), 1., 1, candidate).entered
    assert session.observe(scene(90), 1.2, 2, None) is None
