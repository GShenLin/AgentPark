"""Only a new observation can restore a failed visual stream."""
from threading import Event
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.vision_response import (
    VisualResponseError,
    VisualStreamError,
    can_review_new_frame,
    extract_function_arguments,
    parse_stream_event,
    transport_label,
)
from src.computer_use.realtime.drive import Drive
from src.providers.openai_transport_errors import OpenAIResponseIncompleteError, OpenAITransportError
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_advisory import Strategy, finish_request
from tests.test_computer_use_live import live, wait_for


def test_invalid_tracking_patch_returns_to_visual_review_before_dispatch(game, monkeypatch):
    from src.computer_use.realtime.drive_vision import DriveDetector
    from src.computer_use.realtime.neural_tracker import UntrackableTarget
    service, device = game
    prompts = []
    original = DriveDetector.prepare

    def prepare(self, frame, drive, *args, **kwargs):
        if drive.view == 'track':
            raise UntrackableTarget('Target lacks visual contrast.')
        return original(self, frame, drive, *args, **kwargs)

    monkeypatch.setattr(DriveDetector, 'prepare', prepare)

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='follow', drive=Drive(
                view='track', keys=['w'], target=dict(x=30, y=40, width=20, height=20)))
        assert 'not dispatched' in prompts[-1] and 'visual contrast' in prompts[-1]
        return Decision(kind='done', summary='fresh view')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(prompts) == 2
    assert not device.events


def test_incomplete_model_output_is_not_a_transport_retry():
    assert not can_review_new_frame(OpenAIResponseIncompleteError(response={}, reason='max_output_tokens'))


@pytest.mark.parametrize('failure_count', [1, 2])
def test_interrupted_advisor_does_not_send_the_same_image_twice(failure_count):
    client = Strategy()
    images = []

    def advice(**kw):
        images.append(kw['images'][0][2])
        if len(images) <= failure_count:
            raise OpenAITransportError('private connection details')
        return Advice(note='restored')

    client.advise = advice
    advisor = ParallelAdvisor(client, share_image=True)
    for image in ('one', 'two', 'three'):
        msg = advisor.consult(scope=(1,), goal='verify', live=True, steering=[], trace=[],
                              images=[('frame', 'image/jpeg', image)], cancel=Event())
        finish_request(advisor)
    stats = advisor.close()
    assert images == ['one', 'two']
    assert 'private' not in str(stats)
    assert stats['error'] == (None if failure_count == 1 else 'OpenAITransportError')
    assert ('restored' in msg) == (failure_count == 1)
    assert stats['transport_interruptions'] == [
        dict(source=1, error='OpenAITransportError', recovered_at=2 if failure_count == 1 else None)]


def test_actor_drops_held_input_before_replacing_broken_stream(game):
    service, device = game
    device.relative = lambda dx, dy: None
    frames = []

    def decide(**kw):
        frames.append(kw['prompt_text'])
        if len(frames) == 1:
            return Decision(kind='drive', summary='begin', drive=Drive(view='search', keys=['w']))
        if len(frames) == 2:
            wait_for(lambda: ('w', True) in device.events)
            raise OpenAITransportError('private connection details')
        assert device.events[-1] == ('w', False)
        assert 'OpenAITransportError' in frames[-1]
        return Decision(kind='done', summary='new observation')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(frames) == 3
    assert device.events == [('w', True), ('w', False)]
    assert 'private' not in str(result.to_tool_payload())


def test_visual_stream_and_response_errors_preserve_diagnostic_and_recover_once(game):
    with pytest.raises(VisualStreamError, match='without response.completed') as stream_exc:
        extract_function_arguments(None, 'live_game')
    assert can_review_new_frame(stream_exc.value)
    assert 'without response.completed' in transport_label(stream_exc.value)

    with pytest.raises(VisualResponseError, match='response.incomplete') as inc_exc:
        parse_stream_event({'type': 'response.incomplete'}, 'live_game')
    assert not can_review_new_frame(inc_exc.value)
    assert 'response.incomplete' in transport_label(inc_exc.value)

    service, device = game
    device.relative = lambda dx, dy: None
    prompts = []

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='begin', drive=Drive(view='search', keys=['w']))
        if len(prompts) == 2:
            wait_for(lambda: ('w', True) in device.events)
            raise VisualResponseError('Expected exactly one live_game function call in the completed response.')
        assert 'Expected exactly one live_game function call' in prompts[-1]
        if len(prompts) == 3:
            raise VisualStreamError('Responses stream ended without response.completed.')
        assert device.events[-1] == ('w', False)
        assert 'without response.completed' in prompts[-1]
        return Decision(kind='done', summary='recovered')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(prompts) == 4


def test_repeated_visual_response_error_surfaces_sanitized_cause(game):
    service, _ = game

    def decide(**kw):
        raise VisualResponseError('Expected exactly one live_game function call in the completed response.')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'error'
    assert 'Expected exactly one live_game function call' in result.summary
    assert '(RuntimeError)' not in result.summary


def test_last_budget_visual_response_error_keeps_prior_policy_until_failure_without_extra_calls(game):
    service, device = game
    prompts = []

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='begin', drive=Drive(view='pan', keys=['w']))
        wait_for(lambda: ('w', True) in device.events)
        assert device.events == [('w', True)]
        if len(prompts) == 3:
            assert 'Expected exactly one live_game function call' in prompts[-1]
        raise VisualResponseError('Expected exactly one live_game function call in the completed response.')

    result = run_actor(service, SimpleNamespace(decide_live=decide), budget=3, gameplay=live(service))
    assert result.status == 'error'
    assert 'Expected exactly one live_game function call' in result.summary
    assert '(RuntimeError)' not in result.summary
    assert result.llm_turns == len(prompts) == 3
    assert result.turn_timings[0].reflex['policies'] == 1
    assert device.events == [('w', True), ('w', False)]


@pytest.mark.parametrize('kind', ['validation', 'decision'])
def test_last_budget_schema_and_decision_errors_surface_sanitized_failure(game, kind):
    from src.computer_use.fast_actor.live import LiveDecisionError

    service, _ = game
    calls = []

    def decide(**kw):
        calls.append(1)
        if kind == 'validation':
            return Decision.model_validate(dict(kind='drive', summary='private secret payload',
                                                drive=dict(view='pan', keys=['w', 's'])))
        raise LiveDecisionError('No learning attempt is active.')

    result = run_actor(service, SimpleNamespace(decide_live=decide), budget=2, gameplay=live(service))
    assert result.llm_turns == len(calls) == 2
    if kind == 'validation':
        assert result.status == 'error'
        assert result.summary == 'Visual review failed (ValidationError).'
        assert 'private' not in str(result.to_tool_payload())
    else:
        assert result.status == 'blocked'
        assert result.summary == 'No learning attempt is active.'


@pytest.mark.parametrize('last_kind', ['drive', 'maintain'])
def test_normal_budget_exhaustion_preserves_max_steps_after_schema_retry(game, last_kind):
    service, device = game
    prompts = []

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='move', drive=Drive(view='pan', keys=['w']))
        wait_for(lambda: ('w', True) in device.events)
        assert device.events == [('w', True)]
        if len(prompts) == 2:
            raise VisualResponseError('Expected exactly one live_game function call in the completed response.')
        assert 'Expected exactly one live_game function call' in prompts[-1]
        if last_kind == 'maintain':
            return Decision(kind='maintain', summary='keep moving')
        return Decision(kind='drive', summary='continue', drive=Drive(view='pan', keys=['w']))

    result = run_actor(service, SimpleNamespace(decide_live=decide), budget=3, gameplay=live(service))
    assert result.status == 'max_steps'
    assert 'Review budget exhausted' in result.summary
    assert result.llm_turns == len(prompts) == 3
    assert result.turn_timings[0].reflex['policies'] == 1
    assert device.events == [('w', True), ('w', False)]


@pytest.mark.parametrize(
    'last_behavior',
    ['stale_decision', 'cancelled_on_invalidation', 'visual_response_error_after_invalidation', 'genuine_visual_response_error'],
)
def test_last_budget_stillness_invalidation_stays_max_steps_while_genuine_invalid_response_fails(last_behavior):
    from threading import Condition, Thread
    from time import perf_counter
    import numpy as np
    from src.computer_use.fast_actor.live_session import LivePlan
    from src.computer_use.human_guard import HumanInterruptToken
    from src.computer_use.realtime.capture import Frame
    from src.computer_use.realtime.drive import DriveMatch
    from src.computer_use.realtime.policy import Box, Signal, Tuning
    from src.runtime_cancellation import CancellationRequested
    from tests.test_computer_use_live_cadence import scheduler_fixture

    writer, edges, _ = scheduler_fixture()
    writer.scope = SimpleNamespace(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=['w', 'a', 's', 'd', 'shift'])
    base = perf_counter()
    writer.clock, writer.origin = perf_counter, base
    token = HumanInterruptToken()
    engine = SimpleNamespace(condition=Condition(), cancel=token.signal, token=token, awaiting_foreground=False,
                             latest_frame=None, signal=None, scheduler=writer, origin=base)
    pixels = np.zeros((32, 32, 3), dtype=np.uint8)
    published_gens = []

    class FakeDetector:
        generation = 0

        def prepare(self, frame, drive, catalog=None):
            return drive

        def publish(self, generation, patch):
            self.generation = generation
            published_gens.append(generation)

    detector = FakeDetector()
    view = SimpleNamespace(scope=writer.scope, live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'))
    review2_started, release_review2 = Event(), Event()
    calls = []

    def decide_live(*, prompt_text, images, controls, cancel, **kwargs):
        calls.append(prompt_text)
        if len(calls) == 1:
            return Decision(
                kind='drive', summary='travel with local detour',
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=10,
                            on_stillness=dict(steps=[dict(control='d', duration_ms=220)])),
            )
        review2_started.set()
        assert release_review2.wait(timeout=3.0)
        if last_behavior == 'stale_decision':
            return Decision(kind='drive', summary='stale sprint', drive=Drive(view='pan', keys=['w', 'shift'], travel=True))
        if last_behavior == 'cancelled_on_invalidation':
            raise CancellationRequested('superseded')
        raise VisualResponseError('Expected exactly one live_game function call in the completed response.')

    plan = LivePlan(view, SimpleNamespace(decide_live=decide_live), 'reach exit', [], budget=2, trace=[], hud=None)

    def push_live(seq: int, captured: float, *, stuck: bool = False):
        now = max(perf_counter(), captured)
        frame = Frame(seq=seq, captured=captured, arrived=now, pixels=pixels)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                           generation=detector.generation, offset=None, stuck=stuck)
        sig = Signal(revision=1, seq=seq, captured=captured, arrived=now, since=base, streak=2,
                     match=match, controls=())
        with engine.condition:
            engine.latest_frame, engine.signal = frame, sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()

    worker = Thread(target=lambda: plan._worker(engine, detector), daemon=True)
    worker.start()
    try:
        push_live(1, perf_counter())
        deadline = perf_counter() + 2.0
        while not published_gens and perf_counter() < deadline:
            push_live(2, perf_counter())
        t0 = perf_counter()
        push_live(5, t0)
        assert writer.generation == 1 and writer.down == {'w'}
        push_live(10, t0 + 0.03)
        assert review2_started.wait(timeout=2.0)

        if last_behavior != 'genuine_visual_response_error':
            with engine.condition:
                writer._policy_started_at = t0 - 0.60
                writer.travel.held_since = t0 - 0.60
            push_live(20, perf_counter(), stuck=True)
            assert writer.down == {'d'}

        release_review2.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert plan.calls == len(calls) == 2
        if last_behavior == 'genuine_visual_response_error':
            assert isinstance(plan.failure, VisualResponseError)
            assert 'Expected exactly one live_game function call' in transport_label(plan.failure)
            assert engine.token.reason == 'review_failed'
            assert writer.reviews_discarded == 0
        else:
            assert plan.failure is None
            assert plan.status == 'max_steps'
            assert engine.token.reason == 'review_complete'
            assert writer.reviews_discarded == 1
            assert any('superseded by stillness' in line for line in plan.trace)
            assert ('shift', True) not in edges
    finally:
        token.trigger('closed')
        release_review2.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=1.0)


@pytest.mark.parametrize('cause', ['user_stop', 'duration'])
def test_cancellation_and_prior_policy_stop_take_priority_over_last_budget_visual_response_error(game, cause):
    from src.computer_use.human_guard import HumanInterruptToken

    service, device = game
    token = HumanInterruptToken()
    calls = []

    def decide(**kw):
        calls.append(1)
        if len(calls) == 1:
            return Decision(kind='drive', summary='start', drive=Drive(view='pan', keys=['w']))
        wait_for(lambda: ('w', True) in device.events)
        if cause == 'user_stop':
            token.trigger('double_escape')
        else:
            wait_for(kw['cancel'].is_set)
        raise VisualResponseError('Expected exactly one live_game function call in the completed response.')

    result = run_actor(
        service,
        SimpleNamespace(decide_live=decide),
        budget=2,
        gameplay=live(service, max_ms=120 if cause == 'duration' else None),
        interrupt_token=token,
    )
    assert result.llm_turns == len(calls) == 2
    assert device.events == [('w', True), ('w', False)]
    if cause == 'user_stop':
        assert result.status == 'interrupted_by_user'
    else:
        assert result.status == 'blocked'
        assert 'duration' in result.summary

