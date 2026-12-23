"""Exercise the teaching path without touching the player's real desktop or mission."""
from dataclasses import replace
import json
import uuid
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.player_teaching import TeachingInbox, offer_teaching
from src.runtime_context.agent_runtime_context import AgentRuntimeContext
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.teaching import Curriculum, Finding, TeachingReview
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateMonitor
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.trajectory import Motion


def test_chat_admission_preserves_queue_and_teaches_only_bound_session(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from starlette.requests import Request
    from src.web_backend import node_instance_queue as queue

    sid = 'b'*32
    config = tmp_path/'config.json'
    config.write_text('{"type_id":"agent_node"}', encoding='utf8')
    runtime = Mock()
    runtime._sanitize_graph_id.return_value = 'g'
    runtime._sanitize_node_id.return_value = 'n'
    runtime._resolve_existing_node_id.return_value = 'n'
    runtime._node_config_path.return_value = str(config)
    core = Mock()
    core.node_ops.visible_session_context.return_value = ('g', 'n', None)
    core.access_api.message_access_metadata.return_value = {}
    service = queue.NodeInstanceQueue(NS(core=core, graph_runtime=runtime))
    inbox = TeachingInbox()
    inbox.bind(AgentRuntimeContext(graph_id='g', node_directory=str(tmp_path/'sessions'/sid)))
    items = []

    def append(path, item, **kwargs):
        if items:
            return False
        item['_enqueued_at_epoch_ms'] = 0
        items.append(item)
        return True

    monkeypatch.setattr(queue, '_append_node_pending', append)
    req = Request(dict(type='http', client=('127.0.0.1', 1234), headers=[]))
    msg = queue.SessionMessage(text='Observe the panel', trace_id=uuid.uuid4())
    try:
        assert not service.send_session_message('n', sid, msg, 'g', req)['duplicate']
        assert service.send_session_message('n', sid, msg, 'g', req)['duplicate']
        assert items[0]['delivery'] == 'queue'
        assert [m.text for m in inbox.since(0)] == [msg.text]
    finally:
        inbox.close()


def footage():
    def sample(i):
        image = np.zeros((120, 160, 3), np.uint8)
        image[12:60, 16:80] = 242 if i < 5 else 20
        jpeg = cv2.imencode('.jpg', image)[1].tobytes()
        return Sample(i, i*100, 1, jpeg, None, None, Motion(), 1)
    return Clip(tuple(sample(i) for i in range(10)), (), (), ())


def proposal(**kwargs):
    values = dict(reported_claim=None, prior=None, teaching=None, hypothesis='Bright panel marks a response window',
                  experiment='Try one isolated press', criterion='Check for a confirmation mark',
                  intent='prefer', control='f', source='player', before=2, after=6,
                  feedback='support', evidence='Confirmation mark after input',
                  visual=dict(active=2, clear=6, box=dict(left=100, right=500, top=100, bottom=500)))
    return TeachingReview(findings=[Finding(**dict(values, **kwargs))])


def player(**kwargs):
    return dict(dict(source='player', from_ms=0, through_ms=900, frame_ms=900, incomplete=False,
                     omitted=0, actions=[dict(control='f', at_ms=280, duration_ms=80,
                                              continued=False, held=False)]), **kwargs)


def edges():
    return Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)


def apply(book, clip, digest, **kwargs):
    row, = book.apply(proposal(**kwargs), clip, set(range(10)), {1}, {'f'}, digest)
    return row


def test_real_teaching_wire_contract_requires_nullable_claim(monkeypatch):
    from pydantic import ValidationError
    from src.computer_use.fast_actor.vision_client import FastActorConfig, OpenAIResponsesFastVisionClient
    from src.computer_use.fast_actor.learning.tutor import review_teaching

    result = proposal(teaching=-1, source='statement', before=0, after=9, visual=None)
    wire = result.model_dump()
    assert wire['findings'][0].pop('reported_claim') is None
    with pytest.raises(ValidationError, match='reported_claim'):
        TeachingReview.model_validate(wire)

    def validate(**request):
        tool = request['tool']
        assert tool['name'] == 'learn_player_mechanics' and tool['strict'] is True
        schema = tool['parameters']
        for node in [schema, *schema['$defs'].values()]:
            assert node['additionalProperties'] is False
            assert set(node['required']) == set(node['properties'])
        fields = schema['$defs']['Finding']['properties']
        claim = fields['reported_claim']
        assert 'default' not in claim and {v['type'] for v in claim['anyOf']} == {'null', 'string'}
        assert 0 in fields['before']['enum'] and 9 in fields['after']['enum']
        return result.model_dump_json()

    client = OpenAIResponsesFastVisionClient(FastActorConfig(provider_id='test', model='test'))
    monkeypatch.setattr(client, '_request_function', validate)
    try:
        changes = review_teaching(client, footage(), [dict(number=-1, source='forwarded', text='Check panel')],
                                  Curriculum(), {'f'}, 'exercise', Event())
        assert changes[0]['status'] == 'hypothesis'
    finally:
        client.close()


def test_failed_forwarded_teaching_survives_archive_until_its_own_success(tmp_path):
    note = 'Check the panel'
    clip = footage()
    episode = NS(frames=list(clip.samples), short=NS(controls={'f'}), edges=[], monitor=StateMonitor(),
                 player_trace=None, clip=lambda *, through_frame=None, wait_shadow=True: clip)
    seen = []

    class Reviewer:
        def structured_review(self, name, contract, *args, prompt_text, **kwargs):
            seen.append(json.loads(prompt_text)['teachings'])
            if len(seen) == 1:
                raise RuntimeError('invalid_function_parameters')
            return proposal(teaching=-1, source='statement', before=0, after=9, visual=None)

        def close(self):
            pass

    def attempt(book, first):
        tutor = Tutor(TeachingInbox(), Reviewer, Event(), 'mission', book, inspect_brief=first,
                      preplay=[note, note] if first else [])
        tutor.tick(episode, 0)
        tutor.finish(episode)
        return tutor

    strategy = Strategy()
    failed = attempt(strategy.curriculum, True)
    assert failed.events[0]['status'] == 'failed' and not failed.curriculum.rules
    assert failed.curriculum.pending_teachings == [note] and not strategy.curriculum.pending_teachings
    archive = Archive(tmp_path/'profile.json', 'app')
    strategy.curriculum = failed.curriculum
    archive.save(strategy)
    restored = Strategy()
    archive.restore(restored)
    assert restored.curriculum.pending_teachings == [note]
    retry = attempt(restored.curriculum, False)
    assert retry.events[0]['status'] == 'post_play' and seen[0] == seen[1] and len(seen[1]) == 1
    assert not retry.curriculum.pending_teachings and not retry.curriculum.rules[0].verified
    assert restored.curriculum.pending_teachings == [note]
    restored.curriculum = retry.curriculum
    archive.save(restored)
    clean = Strategy()
    archive.restore(clean)
    assert not clean.curriculum.pending_teachings and len(clean.curriculum.rules) == 1


def test_session_scope_and_async_delivery(tmp_path):
    inbox = TeachingInbox()
    inbox.bind(AgentRuntimeContext(graph_id='g', node_directory=str(tmp_path)))
    origin = perf_counter()
    assert not offer_teaching('g', tmp_path/'other', 't', 'elsewhere')
    assert not offer_teaching('other', tmp_path, 't', 'elsewhere')
    assert offer_teaching('g', tmp_path, 't', 'Check panel')
    assert not offer_teaching('g', tmp_path, 't', 'duplicate')
    assert [x.text for x in inbox.since(0)] == ['Check panel']
    opened, finish = Event(), Event()

    class Model:
        def structured_review(self, name, contract, *args, images, prompt_text, constrain, **kwargs):
            assert name == 'learn_player_mechanics' and images
            constrain(contract.model_json_schema())
            assert json.loads(prompt_text)['teachings'][0]['text'] == 'Check panel'
            opened.set()
            assert finish.wait(3)
            return proposal(teaching=1, source='statement', before=0, after=9, visual=None)

        def close(self):
            pass

    clip = footage()
    episode = NS(frames=list(clip.samples), short=NS(controls={'f'}), edges=[], monitor=StateMonitor(),
                 player_trace=None, clip=lambda *, through_frame=None, wait_shadow=True: clip)
    tutor = Tutor(inbox, Model, Event(), 'mission', Curriculum())
    try:
        tutor.tick(episode, origin)
        assert opened.wait(2), tutor.events
        episode.frames.append(replace(episode.frames[-1], frame=12, ms=1200))
        tutor.tick(episode, origin)
        assert not tutor.prompt(1) and len(tutor.events) == 1
        finish.set()
        tutor.worker.join(3)
        tutor.tick(episode, origin)
        assert 'Bright panel' in tutor.prompt(2), tutor.events
        assert tutor.events[0]['status'] == 'delivered'
        assert tutor.events[0]['available_frame'] == 12
        assert tutor.events[0]['changes'][0]['feedback'] == 'unclear'
        assert not tutor.curriculum.rules[0].verified
    finally:
        finish.set()
        tutor.finish(episode)
        inbox.close()
    assert not offer_teaching('g', tmp_path, 'u', 'closed')


@pytest.mark.parametrize('intent', ['prefer', 'avoid'])
def test_isolated_demo_actor_replication_persistence_and_reversal(tmp_path, intent):
    strategy = Strategy()
    book = strategy.curriculum
    scene = footage()
    demo = replace(scene, player_actions=player())
    assert apply(book, demo, 'a', intent=intent)['status'] == 'hypothesis'
    assert apply(book, demo, 'a', intent=intent, prior=1)['reason'] == 'duplicate'
    actor = replace(scene, inputs=edges())
    assert apply(book, actor, 'b', intent=intent, prior=1, source='actor')['status'] == 'verified'
    archive = Archive(tmp_path/'profile.json', 'app')
    archive.save(strategy)
    restored = Strategy()
    archive.restore(restored)
    assert restored.curriculum.rules[0].verified
    monitor = StateMonitor()
    monitor.install(restored.curriculum.rules)
    active, clear = scene.samples[2].decode(), scene.samples[6].decode()
    assert not monitor.observe(active, 1, 1)
    inhibited = monitor.observe(active, 2, 1)
    assert inhibited == ({'f'} if intent == 'avoid' else set())
    short = ShortHorizon(frozenset(), {'f'}, lambda *args: None)
    epoch = Event()
    short.publish(1, None)
    short.offer_entry(monitor.entries, scene.samples[2], 1., epoch)
    assert not short.pending
    short.publish(2, None, guard=GuardPlan(control='f', hold_ms=90, earliest_ms=100,
                                           latest_ms=30, learned_state=1))
    short.offer_entry(monitor.entries, replace(scene.samples[2], policy=2), 1., epoch)
    assert bool(short.pending) == (intent == 'prefer')
    short.state_reading = epoch, 1., inhibited
    assert ('f' in short.unavailable(epoch, 1.02, .1)) == (intent == 'avoid')
    assert not short.unavailable(epoch, 1.2, .1)
    assert not short.unavailable(Event(), 1.02, .1)
    monitor.observe(active, 3, 1)
    assert not monitor.entries
    monitor.observe(clear, 4, 1)
    monitor.observe(clear, 5, 1)
    assert [e['state'] for e in monitor.transitions] == ['active', 'clear']
    apply(book, actor, 'c', intent=intent, prior=1, source='actor', feedback='contradict')
    assert not book.rules[0].verified


def test_reject_ambiguous_and_unscoped_examples():
    clip = footage()
    book = Curriculum()
    for data in (player(incomplete=True), player(through_ms=350), player(pointer_motion_ms=[230, 500])):
        assert apply(book, replace(clip, player_actions=data), 'x')['status'] == 'rejected'
    mixed = replace(clip, inputs=edges(), player_actions=player())
    assert apply(book, mixed, 'x')['status'] == 'rejected'
    assert apply(book, mixed, 'x', teaching=2)['status'] == 'rejected'
    assert apply(book, mixed, 'x', control='g')['status'] == 'rejected'
    assert apply(book, mixed, 'x', before=11)['status'] == 'rejected'
    assert not book.rules
    assert apply(book, mixed, 'y', teaching=1, source='actor')['feedback'] == 'unclear'


def test_verified_unavailability_gates_cue_and_releases_without_cooldown():
    from src.computer_use.realtime.chunk_runner import ChunkRunner
    from src.computer_use.realtime.color_cues import ColorCue, CueEdge
    runner = ChunkRunner()
    cue = ColorCue(region=dict(x=0, y=0, width=80, height=16), hue=80, rise=.25, control='f')
    signal = NS(seq=9, captured=1., match=NS(generation=1, cue_levels=()))
    event = runner.respond_to_cue(cue, CueEdge(0), signal, 1., unavailable=frozenset({'f'}))
    assert event['state'] == 'learned_unavailable' and not event['triggered']
    assert runner.reflex is None
    assert runner.respond_to_cue(cue, CueEdge(0), signal, 1.01)['triggered']
