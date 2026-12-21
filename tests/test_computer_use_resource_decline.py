"""A continuous loss is actionable without assuming an attack or a separate hit per threshold."""
from dataclasses import replace

import pytest

from src.computer_use.fast_actor.learning.replay import InsufficientEvidence, induce, replay
from src.computer_use.realtime.resource_signal import ResourceHistory
from tests.test_computer_use_temporal_objects import SPEC, fixture


def measure(levels, interval=50, *, obscured=False):
    history = ResourceHistory(.06)
    return [event for i, v in enumerate(levels) if (event := history.observe(
        i, i*interval, v, obscured=obscured and v is None))]


def test_steady_downward_steps_trigger_before_resource_is_exhausted():
    levels = [.95]*3+[.92]*8+[.87]*8+[.83]*8+[.80]*8
    first, second = measure(levels)
    assert (first.before, first.after, first.decline_from) == (.95, .87, 3)
    assert (first.frame, first.at_ms, first.confirmed_ms) == (11, 550, 600)
    assert (second.before, second.after, second.decline_from) == (.87, .80, 19)
    assert first.confirmed_ms < second.at_ms


def test_rising_gap_spike_or_old_low_cannot_accumulate():
    for point in (None, .96, .935):
        assert not measure([.95]*3+[.92]*5+[point]+[.92]*5+[.87]*4)
    assert not measure([.95]*3+[.92]*6+[None]+[.92]*5+[.87]*4, obscured=True)
    assert not measure([.95]*3+[.92]*21+[.87]*3)
    assert not measure([.95]*3+[.92]*8+[.87]+[.92]*7)
    assert not measure([.95]*3+[.92]*8+[.87]*3, interval=190)


def test_fast_loss_precedence_and_fade_handling():
    loss, = measure([.95]*2+[.92]*2+[.78]*4)
    assert loss.decline_from is None and loss.frame == 4
    zero = [.08]*3+[.04]*8+[0.]*3
    assert not measure(zero+[None]*5)
    event, = measure(zero+[0.]*4)
    assert event.decline_from == 3 and event.after == 0
    assert event.confirmed_ms-event.at_ms >= 240


def test_gradual_change_is_not_an_impact_for_prediction_training_or_validation():
    clip = fixture().clip()
    rule, _ = induce(SPEC, clip, 1)
    gradual = replace(clip, samples=tuple(
        replace(sample, loss=replace(sample.loss, decline_from=54)) if sample.loss else sample
        for sample in clip.samples))
    assert gradual.losses and not gradual.discrete_losses
    with pytest.raises(InsufficientEvidence, match='impact_not_measured'):
        induce(SPEC, gradual, 2)
    score, _ = replay(rule, gradual)
    assert score.unknown and not score.matched and not score.unmatched and not score.supported
