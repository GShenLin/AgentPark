import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.mission import Brief, MissionDirector, expert
from src.computer_use.fast_actor.model_routing import Endpoint, route_task
from src.computer_use_settings import ComputerUseSettings
from src.runtime_cancellation import CancellationSignal, CancellationRequested


def image():
    ok, buf = cv2.imencode('.jpg', np.zeros((32, 32, 3), np.uint8))
    assert ok
    return buf.tobytes()


class Client:
    def __init__(self, action='revise', cite=None):
        self.action, self.cite = action, cite
        self.calls = []
        self.closed = False

    def structured_review(self, name, contract, prompt, message, *, images, prompt_text, cancel, validate, constrain):
        schema = contract.model_json_schema()
        constrain(schema)
        assert set(schema['properties']) == set(schema['required'])
        context = json.loads(prompt_text)
        self.calls.append((images, context))
        assert contract is Brief and name == 'coordinate_mission'
        plan = Brief(action=self.action, evidence='visible', actor='inspect', verifier='measure',
                     review='compare', planner='choose', hypothesis='test', counterexample='blocked',
                     frames=self.cite or context['available_frames'])
        validate(plan)
        return plan

    def close(self):
        self.closed = True


class FakeAgent:
    def __init__(self, client):
        self.client = client

    def __call__(self):
        return self.client

    def finish(self):
        pass

    def summary(self):
        return dict(runtime='fake')


def director(path, client, goal='one', application='id'):
    return MissionDirector(ComputerUseSettings(complex_mission=True, replay_frames=3, memory_depth=2),
                           Endpoint('p', 'm', 'low', dict(secret='private')), 'instruction',
                           lambda folder: FakeAgent(client), goal, path, application, CancellationSignal())


def episode():
    frames = [NS(frame=i, ms=i*25, jpeg=image(), obscured=i==2) for i in range(1, 8)]
    return NS(frames=frames, edges=[NS(ms=34, key='a', down=True, dx=0, dy=0, transferred=False, origin='actor')])


def test_replay_scope_and_scoped_advice(tmp_path):
    client = Client()
    first = director(tmp_path, client)
    row = dict(status='stalled', round=1)
    assert first.review(episode(), row) == 'revise'
    images, context = client.calls[0]
    assert len(images) == 3 and context['available_frames'] == [1, 4, 7]
    assert context['evidence']['excluded_obscured'] == 1
    assert context['evidence']['inputs_ms_key_down_dx_dy_transferred_origin'][0][1] == 'a'
    assert len(list(tmp_path.rglob('*.jpg'))) == 3 and client.closed
    assert 'private' not in json.dumps(first.summary())
    assert 'inspect' in first.assignment('actor') and 'inspect' not in first.assignment('planner')
    assert 'choose' in director(tmp_path, Client()).assignment('planner')
    assert not director(tmp_path, Client(), goal='two').history
    assert not director(tmp_path, Client(), application='different').history


def test_unseen_frame_is_not_accepted_and_independent_verdict_survives(tmp_path):
    client = Client(cite=[2])
    d = director(tmp_path, client)
    c = NS(rounds=[dict(status='verified')], stop='goal_verified')
    d.finish_round(c, episode())
    assert c.stop == 'goal_verified' and 'available_frames' in c.rounds[0]['director_error']
    assert not d.history and client.closed and not list(d.folder.rglob('*.json'))
    c.stop = None
    d.finish_round(c, episode())
    assert c.stop == 'director_error'


def test_scene_observer_only_supplies_source_timed_history(tmp_path):
    from src.computer_use.fast_actor.ov25 import SceneHistory, scene_context
    from threading import Event

    history = SceneHistory()
    history.add(11, 25, 'C')
    before = history.snapshot()
    history.add(14, 75, 'C')
    history.add(80, 125, 'B')
    assert before[0]['last_frame'] == 11
    client = Client()
    d = director(tmp_path, client)
    stop = Event()
    d.scene_observer = NS(history=history, stop=stop, close=stop.set, check=lambda: None)
    assert 'historical' in scene_context(d, episode())
    d.review(episode(), {})
    assert stop.is_set() and d.scene_observer is None
    scenes = client.calls[0][1]['evidence']['historical_scene_estimates']
    assert [s['scene'] for s in scenes] == ['map', 'floor_view']
    assert scenes[0]['samples'] == 2 and scenes[1]['last_ms'] == 125
    assert 80 not in client.calls[0][1]['available_frames']
    assert ComputerUseSettings().ov25_observer is False


def test_observation_cancellation_and_pause(tmp_path):
    client = Client(action='pause')
    d = director(tmp_path, client)
    images = [('current', 'image/jpeg', base64.b64encode(image()).decode())]
    d.observe(images, ['attempt'])
    d.worker.join(5)
    assert d.observe(images, []) == 'pause' and not d.assignment('actor')
    assert client.calls[0][1]['evidence']['operator_trace'] == ['attempt']
    d.close()
    d.cancel.set()
    with pytest.raises(CancellationRequested):
        d.review(episode(), {})
    assert len(client.calls) == 1


def test_fast_and_readonly_tasks_never_load_expert_or_research():
    def route(settings, mode='drive', **overrides):
        args = dict(mode=mode, assistance=None, learning=None, controls=None, gameplay=None,
                    reference_query='', progress_timeout_sec=None, provider_id='', model='',
                    automatic=lambda: ('a', 'vision'))
        return route_task(settings, None, **{**args, **overrides})
    fast = ComputerUseSettings(auto_learn=True, assistance='parallel', director_profile='Unknown')
    assert list(route(fast, controls='all').roles) == ['actor']
    for kw in [dict(learning={}), dict(reference_query='query'), dict(assistance='parallel')]:
        with pytest.raises(ComputerUseError, match='ComplexMission'):
            route(fast, **kw)
    team = fast.model_copy(update=dict(complex_mission=True))
    assert list(route(team, mode='guide').roles) == ['actor']
    with pytest.raises(ComputerUseError, match='profile'):
        expert(team, None, None)


def test_director_observes_each_checkpoint_once_and_replays_across_recorder_rollover(tmp_path):
    client = Client()
    d = director(tmp_path, client)
    images = [('view', 'image/jpeg', base64.b64encode(image()).decode())]
    d.observe(images, [], (1, 25))
    d.worker.join(5)
    initial = d.operator_checkpoint()
    notices = [initial] + [d.observe(images, [], (n, n * 25)) for n in range(2, 18)]
    assert sum('inspect' in notice for notice in notices) == 1
    assert 'measure' in d.assignment('verifier')
    clip = episode()
    for frame in clip.frames:
        frame.frame += 100
        frame.ms += 40000
    d.review(clip, dict(round=1))
    frames = client.calls[-1][1]['available_frames']
    assert frames[0] == 1 and frames[-1] == 107 and len(frames) == 3
    assert not d.checkpoints and not d.recent and d.latest is None
    assert 'inspect' in d.operator_checkpoint()
    assert d.operator_checkpoint() == ''


def test_intermediate_menu_does_not_close_checkpoint(tmp_path):
    from src.computer_use.fast_actor.live import Decision
    d = director(tmp_path, Client())
    d.review(episode(), dict(round=1))
    assert 'inspect' in d.operator_checkpoint(persistent=True)
    d.acknowledge(12, Decision(kind='drive', menu_control='right', checkpoint='active', summary='adjacent page'))
    assert 'inspect' in d.operator_checkpoint(persistent=True)
    d.acknowledge(14, Decision(kind='drive', menu_control='escape', checkpoint='observed', summary='label visible'))
    assert not d.operator_checkpoint(persistent=True)
    d.review(episode(), dict(round=2))
    assert 'inspect' in d.operator_checkpoint(persistent=True)


def test_archived_objective_survives_recent_history_and_reading_map_is_not_an_input(tmp_path):
    from src.computer_use.fast_actor.live import Decision
    from src.computer_use.fast_actor.mission_brief import ObjectiveReading

    class Reader(Client):
        def structured_review(self, *args, **kwargs):
            plan = super().structured_review(*args, **kwargs)
            reading = ObjectiveReading(frame=1, title='Delivery', step='Find the station', marker='Tracked')
            return plan.model_copy(update={'objective': reading})

    d = director(tmp_path, Reader())
    d.review(episode(), dict(round=1))
    for i in range(3):
        director(tmp_path, Client()).review(episode(), dict(round=i+2))
    resumed = director(tmp_path, Client())
    assert len(resumed.history) == 2
    assert 'Find the station' in resumed.assignment('planner')
    client = Client()
    replay = director(tmp_path, client)
    _, buf = cv2.imencode('.jpg', np.full((32, 32, 3), 180, np.uint8))
    replay.analyze('observe', [(9, 900, buf.tobytes())], {}, replay.cancel)
    images, context = client.calls[0]
    assert images[0][0].startswith('Historical tracked objective')
    assert base64.b64decode(images[0][2]) == image()
    assert context['available_frames'] == [9]
    assert images[-1][0].startswith('Frame 9,')
    assert not director(tmp_path, Client(), goal='different').objectives.latest
    assert not director(tmp_path, Client(), goal='different').objectives.current
    decision = Decision(kind='drive', menu_control='escape', summary='leave map',
                        map_view=dict(surface='area', marker=dict(x=10, y=10)))
    action = decision.resolve([], [], [])
    assert action.keys == [] and [step.control for step in action.chunk.steps] == ['escape']


def test_director_keeps_round_evidence_when_observations_roll_over(tmp_path):
    d = director(tmp_path, Client())
    d.review(episode(), dict(round=1))
    for seq in range(2, 6):
        d.analyze('observe', [(seq, 100 * seq, image())], {}, d.cancel)
    client = Client()
    new = director(tmp_path, client)
    surface = NS(destination=np.array([20., 30.]), marker=np.array([80., 25.]),
                 destination_label='crossing', itinerary=lambda: [dict(place='start')])
    new.maps = NS(latest=lambda: None, snapshot=lambda: {'city': surface})
    new.review(episode(), dict(round=2))
    payload = client.calls[0][1]
    assert payload['past_rounds'] == ['visible']
    assert payload['maps']['surfaces'] == [dict(surface='city', reference='crossing',
                                                reference_offset_xy=[-60, 5], visits=[dict(place='start')])]


def test_navigation_survives_reopen_as_evidence_for_the_same_mission(tmp_path):
    from src.computer_use.fast_actor.mission_navigation import Navigation
    class RouteClient(Client):
        def structured_review(self, *args, **kwargs):
            plan = super().structured_review(*args, **kwargs)
            return plan.model_copy(update=dict(navigation=Navigation(
                last_crossing='pier to arcade', exhausted=['north gate locked'],
                frontier=['riverside exit'], test='verify next bridge')))
    first = director(tmp_path, RouteClient())
    first.review(episode(), {})
    second = director(tmp_path, Client())
    assert 'north gate locked' in second.assignment('actor')
    client = Client()
    resumed = director(tmp_path, client)
    resumed.review(episode(), {})
    facts = client.calls[0][1]
    assert facts['navigation_memory']['test'] == 'verify next bridge'
    assert 'navigation' not in facts['prior'][0]
    assert not director(tmp_path, Client(), application='another').history


def test_ov25_interleaves_release_and_transition_only_within_observed_interval(tmp_path):
    from src.computer_use.fast_actor.ov25 import SceneHistory
    history = SceneHistory()
    history.add(4, 40, 'C', image())
    history.add(9, 90, 'A', image())
    history.add(26, 260, 'A', image(), (255, 'x'))
    history.add(27, 270, 'A', image(), (219, 'z'))
    history.add(35, 350, 'C', image())
    history.add(56, 560, 'D', image())
    decisions = [(n, n*10, image()) for n in (10, 22, 30, 40, 50)]
    samples, notes = history.interleave(decisions, 5)
    assert [s[0] for s in samples] == [10, 26, 35, 40, 50]
    assert notes[0]['preceding_release_ms_key'] == (255, 'x')
    assert notes[1]['scene_transition']
    assert history.interleave(decisions[-2:], 2) == (decisions[-2:], [])
    client = Client()
    d = director(tmp_path, client)
    d.settings = d.settings.model_copy(update={'replay_frames': 5})
    d.scene_observer = NS(history=history, check=lambda: None)
    d.analyze('observe', decisions, {}, d.cancel)
    images, facts = client.calls[0]
    assert facts['available_frames'] == [10, 26, 35, 40, 50]
    assert len(images) == 5
    assert facts['evidence']['interleaved_frames'][0]['frame'] == 26


def test_only_consecutive_distinct_views_of_same_step_recalled(tmp_path):
    from src.computer_use.fast_actor.mission_brief import ObjectiveReading

    class Reader(Client):
        step = 'Reach station'

        def structured_review(self, *args, **kwargs):
            plan = super().structured_review(*args, **kwargs)
            reading = ObjectiveReading(frame=plan.frames[0], title='Delivery', step=self.step, marker='Tracked')
            return plan.model_copy(update={'objective': reading})

    client = Reader()
    d = director(tmp_path, client)
    frames = [cv2.imencode('.jpg', np.full((32, 32, 3), v, np.uint8))[1].tobytes() for v in (90, 120, 150)]
    for i, jpeg in enumerate([frames[0], frames[1], frames[1]], 1):
        d.analyze('observe', [(i, i*100, jpeg)], {}, d.cancel)
    restored = director(tmp_path, client)
    assert restored.objectives.previous == frames[0]
    client.step = 'Board train'
    restored.analyze('observe', [(4, 400, frames[2])], {}, restored.cancel)
    images, facts = client.calls[-1]
    assert [base64.b64decode(i[2]) for i in images] == frames
    assert facts['available_frames'] == [4]
    assert restored.objectives.previous is None
    assert director(tmp_path, client).objectives.previous is None


def test_scene_change_does_not_replace_an_image_open_for_review(tmp_path):
    from io import StringIO
    from src.computer_use.fast_actor.ov25 import SceneHistory, record_scene
    history = SceneHistory()
    log = StringIO()
    frames = episode().frames
    record_scene(tmp_path, history, log, frames[0], 'A', None, 90)
    first = json.loads(log.getvalue())
    with (tmp_path / first['image']).open('rb') as reading:
        record_scene(tmp_path, history, log, frames[2], 'A', None, 91)
        record_scene(tmp_path, history, log, frames[3], 'C', None, 92)
        assert reading.read() == frames[0].jpeg
    rows = [json.loads(line) for line in log.getvalue().splitlines()]
    assert 'image' not in rows[1]
    assert rows[2]['image'] != first['image']
    assert (tmp_path / rows[2]['image']).read_bytes() == frames[3].jpeg


@pytest.mark.parametrize('fails_twice', [True, False])
def test_director_recovers_interrupted_observation_only_on_a_new_frame(tmp_path, fails_twice):
    from src.providers.curl_types import CurlNetworkError

    class Timeout(Client):
        def structured_review(self, *args, **kwargs):
            raise CurlNetworkError('lost stream', unsent=False, curl_exit_code=28)

    d = director(tmp_path, Timeout())
    images = [('view', 'image/jpeg', base64.b64encode(image()).decode('ascii'))]
    d.observe(images, [], (10, 100))
    d.worker.join()
    first = d.worker
    assert not d.error and d.interrupted['source'] == 10 and not d.history
    d.observe([], [])
    d.observe(images, [], (10, 100))
    assert d.worker is first
    if not fails_twice:
        d.factory = FakeAgent(Client())
    d.observe(images, [], (12, 110))
    d.worker.join()
    if fails_twice:
        with pytest.raises(ComputerUseError, match='lost stream'):
            d.observe(images, [], (13, 120))
    else:
        assert d.summary()['transport_interruptions'][0]['recovered_at'] == 12
        assert d.latest.frame_ids[-1] == 12 and not d.error
