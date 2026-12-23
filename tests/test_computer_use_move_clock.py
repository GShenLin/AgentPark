"""Causal recognition, independent validation, actual dispatch and attribution."""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, MoveClock, Strike
from src.computer_use.realtime.short_horizon import ShortHorizon


NOTE = Strike(move=None, name='swing', windup=15, contact=21,
              box=dict(left=250, top=200, right=750, bottom=800),
              clear=True, outcome='unknown', evidence='visible tool crosses target')
PLAN = GuardPlan(control='f', earliest_ms=180, latest_ms=60, hold_ms=150)


def film(shift=0, *, split=False):
    rng = np.random.default_rng(29)
    images = []
    for i in range(40):
        frame = rng.integers(0, 20, (112, 192, 3), dtype=np.uint8)
        if 9 <= i <= 15:
            frame[22:90, 48+shift:144+shift] = rng.integers(10, 250, (68, 96, 3), dtype=np.uint8)
        images.append(Sample(i, i*40, 1, cv2.imencode('.jpg', frame)[1].tobytes(), None, None,
                             None, int(split and i >= 15)))
    return Clip(tuple(images), (), (), ())


def observe(motor, clip):
    clock = MoveClock(motor.moves)
    return tuple(f for s in clip.samples if (f := clock.observe(s.frame, s.ms, s.segment, s.decode())))


def trained():
    motor = MotorMemory()
    clip = film()
    assert motor.advance(clip, [NOTE], fingerprint(clip))[0]['status'] == 'shadow'
    assert not motor.advance(clip, [NOTE], fingerprint(clip))
    return motor


def test_recognition_translated_prefix_before_contact_and_disjoint_promotion(tmp_path):
    motor = trained()
    clip = film(8)
    predictions = observe(motor, clip)
    assert len(predictions) == 1
    f = predictions[0]
    assert f.frame == NOTE.windup + 1 and not f.validated and f.contact_ms == 840
    assert observe(motor, replace(clip, samples=clip.samples[:17])) == predictions
    assert not observe(motor, film(8, split=True))
    clip = replace(clip, forecasts=predictions)
    changed = motor.advance(clip, [NOTE.model_copy(update=dict(move=1))], fingerprint(clip))
    assert changed[0]['status'] == 'calibrated' and changed[0]['timing_result'] == 'observation_only'
    assert not motor.moves[0].trials
    strategy = Strategy()
    strategy.detectors.motor = motor
    store = Archive(tmp_path/'profile.json', 'app')
    store.save(strategy)
    other = Strategy()
    store.restore(other)
    assert other.detectors.motor == motor
    assert observe(other.detectors.motor, film(4))[0].validated


def setup_guard():
    short = ShortHorizon(frozenset(), ['f'], None)
    short.publish(1, None, guard=PLAN)
    f = Forecast(1, 15, 600, 840, .94, 1., True)
    move = trained().moves[0]
    move.prefixes[0] = move.prefixes[0].model_copy(update=dict(verified=True))
    move.classify(True)
    move.residuals.append(0)
    epoch = Event()
    short.offer_contact(f, move, 2, 2., epoch)
    assert short.appointment is None
    short.offer_contact(f, move, 1, 2., epoch)
    return short, epoch, ChunkRunner(), f, move


def tick(short, epoch, chunks, t):
    signal = SimpleNamespace(seq=19, captured=t-.01, match=SimpleNamespace(generation=1))
    short.select(signal, epoch, chunks, t, .18)


def test_schedule_edges_actual_time_feedback_and_experiment():
    short, epoch, chunks, f, move = setup_guard()
    tick(short, epoch, chunks, 2.115)
    assert not chunks.reflex
    tick(short, epoch, chunks, 2.124)
    assert chunks.active_controls(2.124)[0] == {'f'}
    chunks.record_press('f', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.active_controls(2.30)
    event = short.history[-1]
    assert event['state'] == 'finished' and event['lead_ms'] == 120
    edge = Edge(724, 1, 'f', True, 0, 0, 15)
    clip = replace(film(4), forecasts=(f,), trials=(event,), inputs=(edge,))
    motor = MotorMemory(moves=[move], serial=1)
    note = NOTE.model_copy(update=dict(move=1, outcome='hit'))
    motor.advance(clip, [note], fingerprint(clip))
    assert move.trials[0].actual_ms == 116
    assert move.experiment(PLAN) != 120


@pytest.mark.parametrize('kind', ['late', 'policy', 'paused'])
def test_stale_or_late_forecasts_never_dispatch(kind):
    short, epoch, chunks, _, _ = setup_guard()
    if kind == 'policy':
        short.publish(2, None, guard=PLAN)
    if kind == 'paused':
        epoch.set()
    tick(short, epoch, chunks, 2.19 if kind == 'late' else 2.13)
    assert not chunks.reflex


@pytest.mark.parametrize('case', ['assisted', 'no_press', 'unknown', 'confound', 'yielded'])
def test_no_false_success(case):
    short, epoch, chunks, f, move = setup_guard()
    tick(short, epoch, chunks, 2.12)
    chunks.record_press('f', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.active_controls(2.32)
    event = short.history[-1]
    if case == 'yielded':
        event['yielded'] = {'f':'occupied'}
    edges = [] if case == 'no_press' else [Edge(723, 1, 'f', True, 0, 0, 15)]
    if case == 'confound':
        edges.append(Edge(740, 1, 'x', True, 0, 0))
    player = dict(incomplete=False, through_ms=1120, actions=[dict(at_ms=700, duration_ms=150)])
    clip = replace(film(4), forecasts=(f,), trials=(event,), inputs=tuple(edges),
                   player_actions=player if case == 'assisted' else None)
    motor = MotorMemory(moves=[move], serial=1)
    note = NOTE.model_copy(update=dict(move=1, outcome='unknown' if case == 'unknown' else 'perfect'))
    motor.advance(clip, [note], fingerprint(clip))
    assert not move.trials


def test_refutation_disarms_and_does_not_grant_credit():
    motor = trained()
    motor.moves[0].prefixes[0] = motor.moves[0].prefixes[0].model_copy(update=dict(verified=True))
    motor.moves[0].classify(True)
    motor.moves[0].residuals.append(12)
    fresh = film(8)
    forecast, = observe(motor, fresh)
    fresh = replace(fresh, forecasts=(forecast,))
    row, = motor.advance(fresh, [], fingerprint(fresh), [forecast.frame])
    assert row['status'] == 'refuted'
    assert not motor.moves[0].validated
    assert not motor.moves[0].trials


def test_confirmed_precision_and_timing_are_distinct():
    short, epoch, chunks, f, move = setup_guard()
    tick(short, epoch, chunks, 2.12)
    chunks.record_press('f', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.active_controls(2.32)
    clip = replace(film(4), forecasts=(replace(f, contact_ms=824),), trials=tuple(short.history),
                   inputs=(Edge(721, 1, 'f', True, 0, 0, 15),))
    motor = MotorMemory(moves=[move], serial=1)
    note = NOTE.model_copy(update=dict(move=1, outcome='perfect'))
    row, audit = motor.advance(clip, [note], fingerprint(clip))
    assert audit['status'] == 'guard_audit' and audit['dispatch_error_ms'] == 17
    assert row['error_ms'] == 16
    assert move.trials[0].actual_ms == 119
    assert move.trials[0].result == 'perfect'
    assert move.experiment(PLAN) == 120


def test_repeated_phase_stays_in_complete_move_index():
    motor = trained()
    for i in range(2, 11):
        note = NOTE.model_copy(update=dict(name=str(i)))
        motor.advance(film(i), [note], f'clip-{i}')
    assert len(motor.moves) == len(motor.index()) == 10
    assert motor.index()[-1] == {'id': 1, 'name': 'swing', 'validated': False}
    motor = MotorMemory.model_validate_json(motor.model_dump_json())
    motor.advance(film(12), [NOTE.model_copy(update=dict(move=1))], 'latest')
    assert len(motor.moves) == 10
    assert motor.moves[0].number == 1 and len(motor.moves[0].prefixes) == 2
    assert not motor.moves[0].validated


def test_wrong_identity_is_timing_evidence_only_and_changes_next_experiment():
    from src.computer_use.realtime.resource_signal import Loss
    short, epoch, chunks, f, move = setup_guard()
    tick(short, epoch, chunks, 2.12)
    chunks.record_press('f', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    chunks.clear()
    clip = film(8)
    samples = list(clip.samples)
    samples[20] = replace(samples[20], loss=Loss(19, 760, 800, .8, .7))
    clip = replace(clip, samples=tuple(samples), forecasts=(f,), trials=tuple(short.history),
                   inputs=(Edge(728, 1, 'f', True, 0, 0, 15),))
    note = NOTE.model_copy(update=dict(contact=19, name='different', outcome='hit'))
    motor = MotorMemory(moves=[move], serial=1)
    before = move.experiment(PLAN)
    events = motor.advance(clip, [note], fingerprint(clip))
    assert events[-1]['finding'] == 'identity_unconfirmed'
    assert events[-1]['dispatch_error_ms'] == 8 and events[-1]['lead_before_drop_ms'] == 32
    assert not move.trials and move.residuals == [0]
    assert move.experiment(PLAN) != before
    assert not move.exposures[0].complete


def test_actor_authority():
    short = ShortHorizon(frozenset(), ['x'], None)
    with pytest.raises(ComputerUseError):
        short.publish(1, None, guard=PLAN)
    assert 'guard' not in live_tool(['x'])['parameters']['properties']
    assert "'enum': ['x']" in str(live_tool(['x'], learning=True)['parameters']['properties']['guard'])


def test_strict_provider_accepts_only_standalone_refs():
    from src.computer_use.fast_actor.learning.incident_review import IncidentReview
    from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints
    from src.computer_use.fast_actor.vision_response import VisualRequestError, parse_stream_event

    def check(node):
        if isinstance(node, dict):
            if '$ref' in node:
                assert list(node) == ['$ref']
            for value in node.values():
                check(value)
        elif isinstance(node, list):
            for value in node:
                check(value)

    for contract in (IncidentReview, Assessment):
        schema = contract.model_json_schema()
        evidence_constraints({1, 2, 3}, Clip((), (), (), ()))(schema)
        assert set(schema['required']) == set(schema['properties'])
        check(schema)
    event = dict(type='error', error=dict(code='invalid_function_parameters', message='private'))
    with pytest.raises(VisualRequestError, match='invalid_function_parameters') as exc:
        parse_stream_event(event, function_name='review_incident')
    assert 'private' not in str(exc.value)
