from contextlib import nullcontext
import json
from types import SimpleNamespace
import threading
import zipfile

from PIL import Image
import pytest

from src.computer_use import runtime, watch
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.review import InvalidReviewEvidence, TemporalReviewResult
from src.computer_use.service import ComputerUseService
from src.computer_use.timeline import Sample, Timeline, select_samples
from src.computer_use.watch_annotations import project_drawing
from src.desktop_annotations.contracts import AnnotationDrawing
from src.runtime_cancellation import CancellationRequested
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from src.tool.tool_result_processing import process_tool_result_outcome


WINDOW = dict(id=7, pid=123, app='test', process_started='now', is_foreground=True)


class Backend:
    def __init__(self):
        self.count = 0
        self.lost = False
        self.bounds = (-900, 50, -400, 300)

    def resolve(self, window):
        assert window == WINDOW
        if self.lost:
            raise ComputerUseError('Window replaced')
        return dict(window)

    def rectangle(self, window):
        return self.bounds

    def capture(self, window, cancel, mode):
        assert mode == 'window'
        self.count += 1
        return Image.new('RGB', (500, 250), (self.count % 256, 10, 30))


@pytest.fixture
def app(monkeypatch, tmp_path):
    service = ComputerUseService(Backend())
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    monkeypatch.setattr(runtime, '_service', service)
    player = SimpleNamespace(arm=lambda: None, close=lambda: None, changed=threading.Event(),
                             snapshot=lambda *_: dict(source='player', held=['w'], events=[]))
    monkeypatch.setattr(watch, 'observation_guard', lambda *_: nullcontext((SimpleNamespace(), player)))
    monkeypatch.setattr('src.computer_use.watch_tools.resolve_agent_working_directory', lambda _: str(tmp_path))
    with tool_task_scope(agent):
        yield tools, service, runtime.owner_for_agent(agent)
    assert service.watch_for(runtime.owner_for_agent(agent)) is None


def start(tools, **options):
    result = tools.execute_tool_result('start_window_watch', dict(window=WINDOW, fps=15, **options))
    assert result.status == 'running', result.model_output()
    assert result.result['progress']['read_only']
    return result.result['task_id']


def read(tools, task_id, **kwargs):
    return json.loads(tools.execute_tool('read_window_watch', dict(task_id=task_id, **kwargs)))


def test_timeline_bounds_and_peak_selection():
    ring = Timeline(1, byte_limit=10)
    for i in range(1, 8):
        ring.append(Sample(i, i*50, 'utc', 2, 2, 99 if i == 5 else 1, 0, 0, b'xx'))
    assert ring.size == 10 and ring.stats()['evicted'] == 2
    assert [x.seq for x in select_samples(ring.interval(1), 3, True)] == [3, 5, 7]
    assert [x.seq for x in select_samples(ring.interval(1, 6), 2, False)] == [3, 6]
    ring.append(Sample(8, 2000, 'utc', 2, 2, 0, 0, 0, b'x'))
    assert len(ring.frames) == 1
    with pytest.raises(ComputerUseError, match='expired'):
        ring.interval(1, 7)


def test_watch_isolation_history_export_and_stop(app):
    tools, service, owner = app
    task_id = start(tools)
    assert service.watch_for('stranger', task_id) is None
    assert read(tools, 'unowned')['status'] == 'exception'
    assert read(tools, task_id, wait_for='frame', after=999, wait_seconds=0)['ready'] is False
    assert read(tools, task_id, limit=5)['status'] == 'exception'
    assert read(tools, task_id, export='false')['status'] == 'exception'
    assert not tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='enable')).ok
    assert not tools.execute_tool_result('start_window_watch', dict(window=WINDOW)).ok
    for method in ('activate_window', 'launch_app', 'act_sequence', 'click'):
        with pytest.raises(ComputerUseError, match='Read-only'):
            service.call(method, owner, {})
    with pytest.raises(ComputerUseError, match='read-only'), service.controlling():
        pytest.fail('Control must be denied')
    result = read(tools, task_id, wait_for='frame', after=4, limit=4, export=True)
    assert result['review_calls'] == 0 and result['ready'] and not service.observations
    assert 'observation_id' not in result and 'observation_id' not in result['screenshots'][0]
    processed = process_tool_result_outcome(result)
    assert len(processed.images) == 4 and 'Historical sample' in processed.images[0]['label']
    assert all('"held":["w"]' in image['label'] for image in processed.images)
    assert processed.images[0]['base64'] not in processed.cleaned_result
    with zipfile.ZipFile(result['archive_path']) as archive:
        metadata = json.loads(archive.read('timeline.json'))
        assert len(metadata['frames']) == result['interval_count']
        assert archive.read('000001.jpg').startswith(b'\xff\xd8')
    task = tools.execute_tool_result('stop_tool_task', {'task_id': task_id})
    assert task.status == 'stopped'
    assert service.watch_for(owner) is None


def test_watch_identity_loss_terminates_without_a_new_target(app):
    tools, service, owner = app
    task_id = start(tools)
    service.backend.lost = True
    result = tools.execute_tool_result('wait_tool_task', dict(task_id=task_id, wait_seconds=2))
    assert not result.ok and 'Window replaced' in result.error
    assert service.watch_for(owner) is None


@pytest.mark.parametrize('stale', ['valid', 'out_of_bounds', 'cancelled', 'invalid_response'])
def test_model_does_not_block_capture_and_stale_reviews_are_dropped(app, monkeypatch, stale):
    tools, service, owner = app
    entered, release = threading.Event(), threading.Event()
    questions = []

    def review(self, *, prompt_text, images, cancel):
        questions.append(prompt_text)
        assert all('"held":["w"]' in label and 'Image window 7' in label for label, _, _ in images)
        if len(questions) == 1:
            entered.set()
            assert release.wait(3)
            assert cancel.is_set()
            if stale == 'cancelled':
                raise CancellationRequested('superseded')
            if stale == 'invalid_response':
                raise InvalidReviewEvidence('Temporal review cited a frame that was not supplied.')
            if stale == 'out_of_bounds':
                return TemporalReviewResult(summary='obsolete', finding=True, frame_ids=[len(images) + 1])
        return TemporalReviewResult(summary=prompt_text, finding=True, frame_ids=[len(images)])

    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', review)
    task_id = start(tools, question='old', max_reviews=2, review_interval_sec=2)
    assert entered.wait(3)
    count = service.backend.count
    assert read(tools, task_id, wait_for='frame', after=count+2, wait_seconds=1)['ready']
    assert tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='new')).ok
    release.set()
    result = read(tools, task_id, wait_for='finding', wait_seconds=4)
    assert result['ready'] and questions == ['old', 'new']
    assert [r['summary'] for r in result['reviews']] == ['new']
    review_result = result['reviews'][0]
    assert review_result['evidence_seq'] == [review_result['samples'][-1]['seq']]
    service.watch_for(owner).token.trigger('double_escape')
    final = json.loads(tools.execute_tool('wait_tool_task', dict(task_id=task_id, wait_seconds=2)))
    assert final['status'] == 'interrupted_by_user' and not service.watch_for(owner)
    assert final['cleanup_status'] == 'complete' and final['review_worker_stopped']


def test_review_cancellation_without_steering_is_a_failure(app, monkeypatch):
    tools, service, owner = app
    calls = []

    def review(self, **kwargs):
        calls.append(kwargs['prompt_text'])
        raise CancellationRequested('reviewer cancelled independently')

    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', review)
    task_id = start(tools, question='watch', review_interval_sec=30, max_reviews=2)
    active = service.watch_for(owner, task_id)
    active.steer('now')
    result = tools.execute_tool_result('wait_tool_task', dict(task_id=task_id, wait_seconds=2))
    assert not result.ok and result.status != 'stopped'
    assert 'reviewer cancelled independently' in result.error
    assert active.token.reason == 'review_error' and calls == ['now']
    assert service.watch_for(owner) is None


@pytest.mark.parametrize('reason', ['double_escape', 'hud_stop_button', 'upstream', 'duration', 'capture_error'])
def test_stop_reports_unfinished_reviewer(app, monkeypatch, reason):
    tools, service, owner = app
    monkeypatch.setattr(watch, '_REVIEW_JOIN_TIMEOUT_SEC', 0.02)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def review(self, **kwargs):
        entered.set()
        try:
            assert release.wait(10)
            return TemporalReviewResult(summary='late', finding=False, frame_ids=[])
        finally:
            exited.set()

    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', review)
    task_id = start(tools, question='watch', review_interval_sec=30)
    active = service.watch_for(owner, task_id)
    try:
        active.steer('now')
        assert entered.wait(2)
        if reason == 'upstream':
            tools.execute_tool_result('stop_tool_task', dict(task_id=task_id))
        elif reason == 'capture_error':
            service.backend.lost = True
        else:
            active.token.trigger(reason)
        final = json.loads(tools.execute_tool('wait_tool_task', dict(task_id=task_id, wait_seconds=2)))
        expected = 'interrupted_by_user' if reason in {'double_escape', 'hud_stop_button'} else 'cancellation_failed'
        assert final['status'] == expected and final['interrupt_reason'] == reason
        assert final['capture_stopped'] and not final['review_worker_stopped']
        assert final['cleanup_status'] == 'incomplete' and not exited.is_set()
        if reason == 'capture_error':
            assert 'Window replaced' in final['error']
        assert service.watch_for(owner) is None
    finally:
        release.set()
        assert exited.wait(2)


def test_model_failure_propagates_and_releases(app, monkeypatch):
    tools, service, owner = app
    def fail(self, **kw):
        raise RuntimeError('model offline')
    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', fail)
    task_id = start(tools, question='watch', review_interval_sec=2)
    result = tools.execute_tool_result('wait_tool_task', dict(task_id=task_id, wait_seconds=4))
    assert not result.ok and 'model offline' in result.error and not service.watch_for(owner)


def test_annotation_projection_and_stale_bounds(app):
    tools, service, owner = app
    task_id = start(tools)
    active = service.watch_for(owner)
    sample = active.timeline.interval(1, 1)[0]
    display = dict(id='2', physical_bounds=dict(x=-1000, y=0, width=1000, height=500))
    arrow = dict(kind='arrow', x=0, y=0, to_x=1, to_y=1, color='cyan')
    drawing = AnnotationDrawing(action='replace', frame_id='1', duration_seconds=2, shapes=[arrow])
    mapped = project_drawing(drawing, sample.bounds, [display])
    assert mapped['drawing']['shapes'][0] == dict(arrow, x=.1, y=.1, to_x=.6, to_y=.6)
    service.backend.bounds = (100, 50, 600, 300)
    with pytest.raises(ComputerUseError, match='moved'):
        service.annotation_target(owner, active, sample.bounds, None)
    runtime.close_agent_desktop_tasks(tools.agent)
    result = json.loads(tools.execute_tool('wait_tool_task', dict(task_id=task_id, wait_seconds=1)))
    assert result['status'] == 'stopped' and result['reason'] == 'skill_deactivated'


def test_watch_steer_wakes_sleeping_review_and_guards_null_deltas_and_bounds(app, monkeypatch):
    import time as _time
    # Null delta inside interior frames must never crash keyframe selection.
    samples = [Sample(i, i * 100, 'utc', 2, 2, None if i == 2 else float(i), 0, 0, b'x') for i in range(1, 6)]
    assert [s.seq for s in select_samples(samples, 3, True)] == [1, 4, 5]

    tools, service, owner = app
    seen = []

    def review(self, *, prompt_text, images, cancel):
        seen.append(prompt_text)
        return TemporalReviewResult(summary=f'got:{prompt_text}', finding=True, frame_ids=[1])

    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', review)
    # Long review_interval_sec=30; steer must wake the sleeper immediately instead of waiting 30s.
    task_id = start(tools, question='initial', max_reviews=2, review_interval_sec=30)
    assert read(tools, task_id, wait_for='frame', after=1, wait_seconds=2)['ready']
    t0 = _time.monotonic()
    assert tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='urgent check')).ok
    result = read(tools, task_id, wait_for='finding', wait_seconds=3)
    assert result['ready'] and (_time.monotonic() - t0) < 2.5
    assert seen == ['urgent check']
    assert result['reviews'][0]['summary'] == 'got:urgent check'
    tools.execute_tool_result('stop_tool_task', {'task_id': task_id})

    # Out-of-bounds frame_ids from a custom reviewer must fail cleanly rather than IndexError.
    def bad_review(self, *, prompt_text, images, cancel):
        return TemporalReviewResult(summary='bad', finding=True, frame_ids=[len(images) + 5])

    monkeypatch.setattr(watch.OpenAIResponsesFastVisionClient, 'review', bad_review)
    task_id2 = start(tools, question='check', max_reviews=1, review_interval_sec=30)
    assert read(tools, task_id2, wait_for='frame', after=1, wait_seconds=2)['ready']
    assert tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id2, instruction='now')).ok
    failed = tools.execute_tool_result('wait_tool_task', dict(task_id=task_id2, wait_seconds=3))
    assert not failed.ok and 'not supplied' in failed.error


def test_registered_background_control_steers_only_matching_task(desktop_defaults, app, monkeypatch):
    from src.computer_use.fast_actor import FastActorResult, FastDesktopActor
    tools, _, _ = app
    delivered = threading.Event()

    def fake_run(self, *, steering_queue, **kwargs):
        assert delivered.wait(3)
        assert steering_queue.drain() == ['new goal']
        return FastActorResult(status='completed', summary='verified', steps_executed=0, llm_turns=1, elapsed_ms=1)

    monkeypatch.setattr(FastDesktopActor, 'run', fake_run)
    result = tools.execute_tool_result('start_desktop_task', dict(goal='initial'))
    assert result.status == 'running'
    task_id = result.result['task_id']
    try:
        assert not tools.execute_tool_result('steer_desktop_task', dict(task_id='stale', instruction='wrong')).ok
        assert tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='new goal')).ok
    finally:
        delivered.set()
    report = json.loads(tools.execute_tool('wait_tool_task', dict(task_id=task_id, wait_seconds=2)))
    assert report['actor_status'] == 'completed'
    assert not tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='late')).ok
