"""Replay control ownership and feedback selection with a virtual device."""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.live_memory import LiveMemory
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.human_guard import HumanInterruptToken
from src.runtime_cancellation import CancellationRequested
from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints, timeline, review_candidates
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.prefix_match import locate, motion_support
from src.computer_use.realtime.short_horizon import ShortHorizon
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture
from tests.test_computer_use_teaching import footage
from tests.test_computer_use_visual_events import approach, ENTRY, LOSS


@pytest.mark.parametrize('renew', [False, True])
def test_loop_submitted_just_before_confirmed_loss_does_not_continue_afterward(renew):
    writer, edges, tick = scheduler_fixture()
    initial = approach(repeat=True)
    writer.pending = 1, initial
    tick(27.8, gauge=ENTRY)
    epoch = writer.control_epoch
    chunk = initial.on_gauge.action
    if not renew:
        chunk = chunk.model_copy(update=dict(interval_ms=8100))
    writer.measured_chunk = 2
    writer.pending = 2, Drive(view='pan', keys=['w'], chunk=chunk, cues=RULES)
    tick(32.388, generation=2, gauge=ENTRY)
    assert 'mouse_left' in writer.down
    tick(32.432, generation=2, gauge=LOSS, cue=0)
    assert writer.chunks.base is None and 'a' in writer.down
    assert writer.chunks.gauge_losses[-1]['retired_chunk'] == 2
    tick(44.4, generation=2, gauge=LOSS)
    assert writer.down == {'w'} and edges.count(('mouse_left', True)) == 1
    assert writer.control_epoch is epoch and not epoch.is_set()
    assert not writer.interrupts


def test_primary_actor_guard_adopts_measurement_when_armed_before_entry():
    short = ShortHorizon(frozenset(), ['x'], None)
    short.publish(1, None, guard=GuardPlan(control='x', earliest_ms=240, latest_ms=70, hold_ms=120))
    short.entered(210, measuring=True)
    assert short.guard
    short.retire_measured_choices(1)
    assert short.guard is None and short.allow_experiment


def test_review_uses_same_intervention_frames_for_film_prompt_and_corrections():
    samples = footage().samples
    forecasts = tuple(Forecast(move, frame, frame*100, frame*100+140, .44, 1., False)
                      for frame, move in [(1, 7), (3, 8), (4, 8), (7, 9), (8, 10)])
    trials = tuple(dict(reason='timed_guard', frame=i, move=m, control='x', presses={'x': 1})
                   for i, m in ((1, 7), (3, 8), (4, 8)))
    clip = replace(footage(), samples=samples, trials=trials, forecasts=forecasts)
    assert {f.frame for f in review_candidates(clip)} == {1, 4}
    _, data, frames = timeline(clip)
    schema = Assessment.model_json_schema()
    evidence_constraints(frames, clip)(schema)
    listed = {row['frame'] for row in data['candidate_phases']}
    permitted = set(schema['properties']['false_alarms']['items']['enum'])
    assert {1, 4} == listed == permitted <= frames


@pytest.mark.parametrize('state', ['completed', 'cancelled', 'write_error'])
def test_only_durable_review_reaches_receipt_and_next_session(tmp_path, state):
    campaign = Campaign.__new__(Campaign)
    campaign.memory = LiveMemory()
    options = SimpleNamespace(resource=None)
    campaign.revision, campaign.strategy = campaign.memory.acquire_strategy('scene', options)
    campaign.archive = Archive(tmp_path/'profile.json', 'app')
    signal = Event()
    campaign.review_cancel = RunCancellation(signal, HumanInterruptToken())
    campaign.strategy.number = 1
    report = dict(status='reviewed', id=1)
    row, receipt = {}, {}
    if state == 'completed':
        campaign._publish_review(row, receipt, report)
        assert receipt == dict(status='committed', durable=True, latest=1)
        assert row == dict(review=report)
        assert campaign.archive.path.exists()
    else:
        if state == 'cancelled':
            signal.set()
        else:
            campaign.archive.path.parent.write_text('obstruction')
        with pytest.raises(CancellationRequested if state == 'cancelled' else OSError):
            campaign._publish_review(row, receipt, report)
        assert receipt == dict(status='generated')
        assert row == dict(uncommitted_review=report)
        assert not campaign.archive.path.exists()
    _, strategy = campaign.memory.acquire_strategy('scene', options)
    assert strategy.number == int(state == 'completed')


def test_temporal_alignment_rejects_identical_endpoints_with_wrong_middle():
    rng = np.random.default_rng(322)
    prefix = rng.integers(0, 255, size=(14, 18, 4), dtype=np.uint8)
    view = np.zeros((28, 48, 4), dtype=np.uint8)
    view[4:18, 8:26] = prefix
    score, x, y, patch = locate(view, prefix, .25)
    assert (x, y) == (8, 4) and score > .99 and motion_support(patch, prefix) > .99
    view[:, :, 1] = view[:, :, 2]
    score, x, y, patch = locate(view, prefix, .25)
    assert score > .5 and not motion_support(patch, prefix)
    assert locate(view, prefix, .99) is None
