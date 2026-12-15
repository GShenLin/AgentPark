import threading
import time
from types import SimpleNamespace

from PIL import Image

from src.computer_use.fast_actor import FastActorResult
from src.computer_use.frame_diff import downscale_luma
from src.desktop_capture.adaptive_pusher import AdaptiveFramePusher
from src.desktop_capture.contracts import CapturedFrame
from src.providers.voice_tools import voice_tools, voice_tool_instructions
from src.web_backend.node_voice_desktop import VoiceDesktopCommand, VoiceDesktopControl


def test_voice_tools_catalog_registers_desktop_control_tools():
    names = {tool['name'] for tool in voice_tools()}
    assert {'operate_desktop', 'steer_desktop_operation', 'stop_desktop_operation'}.issubset(names)
    instructions = voice_tool_instructions('context')
    assert 'operate_desktop' in instructions
    assert 'steer_desktop_operation' in instructions
    assert 'stop_desktop_operation' in instructions


def test_adaptive_frame_pusher_throttles_and_pushes_only_on_visual_change():
    now = [0.0]
    frames = [
        Image.new('RGB', (320, 180), (10, 10, 10)),    # initial push
        Image.new('RGB', (320, 180), (10, 10, 10)),    # unchanged -> skip
        Image.new('RGB', (320, 180), (200, 200, 200)), # changed, but within throttle -> skip
        Image.new('RGB', (320, 180), (200, 200, 200)), # changed, after throttle -> push!
        Image.new('RGB', (320, 180), (200, 200, 200)), # unchanged again -> skip
    ]
    idx = [0]
    published = []

    def grab():
        img = frames[idx[0]]
        idx[0] += 1
        return downscale_luma(img), CapturedFrame(
            display_id='d1', captured_at='now', width=320, height=180, image='data:image/jpeg;base64,YQ==',
        )

    pusher = AdaptiveFramePusher(
        grab_frame=grab,
        publish_frame=lambda f: (published.append(f), f'frame_{len(published)}')[1],
        is_alive=lambda: True,
        min_push_interval_sec=2.0,
        change_threshold=2.0,
        clock=lambda: now[0],
    )

    assert pusher.poll_once() is True
    assert len(published) == 1
    now[0] = 0.5
    assert pusher.poll_once() is False
    now[0] = 1.0
    assert pusher.poll_once() is False  # changed but throttled
    now[0] = 2.5
    assert pusher.poll_once() is True   # changed and throttle passed
    assert len(published) == 2
    now[0] = 5.0
    assert pusher.poll_once() is False  # unchanged
    assert pusher.pushed_count == 2


def test_voice_desktop_control_operate_steer_and_stop(monkeypatch):
    monkeypatch.setattr('src.web_backend.node_voice_desktop.has_owner_access', lambda _req: True)
    steered_events = []
    started_evt = threading.Event()
    finish_evt = threading.Event()

    class FakeActor:
        def run(self, *, owner, goal, window_hint='', interrupt_token=None, steering_queue=None, **_kwargs):
            started_evt.set()
            while not finish_evt.is_set():
                if interrupt_token is not None and interrupt_token.is_triggered:
                    return FastActorResult(
                        status='interrupted_by_user',
                        summary=interrupt_token.detail,
                        interrupt_reason=interrupt_token.reason,
                        steps_executed=1,
                        llm_turns=1,
                        elapsed_ms=25,
                    )
                if steering_queue is not None:
                    steered_events.extend(steering_queue.drain())
                time.sleep(0.01)
            return FastActorResult(
                status='completed', summary='Done', steps_executed=2, llm_turns=1, elapsed_ms=30,
            )

    lease = SimpleNamespace(finished=None, call=None, visual_generation=0, visual_lock=threading.RLock())
    voice = SimpleNamespace(
        _lock=threading.RLock(),
        core=SimpleNamespace(graph_runtime=SimpleNamespace(_sanitize_graph_id=lambda g: g)),
        _lease=lambda *args: lease,
    )
    req = SimpleNamespace(headers={})
    ctrl = VoiceDesktopControl(voice, actor_factory=lambda _cfg: FakeActor())

    accepted = ctrl.apply('n1', 'sess1', VoiceDesktopCommand(action='operate', goal='Open settings'), req)
    assert accepted['accepted'] is True and accepted['status'] == 'running'
    assert started_evt.wait(timeout=1.0)

    steered = ctrl.apply('n1', 'sess1', VoiceDesktopCommand(action='steer', instruction='Use dark mode'), req)
    assert steered['steered'] is True
    deadline = time.monotonic() + 1.0
    while 'Use dark mode' not in steered_events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert 'Use dark mode' in steered_events

    stopped = ctrl.apply('n1', 'sess1', VoiceDesktopCommand(action='stop'), req)
    assert stopped['stopped'] is True
    deadline = time.monotonic() + 1.0
    while True:
        snap = ctrl.status('n1', 'sess1', req)
        if snap['operation']['status'] != 'running' or time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    assert snap['operation']['status'] == 'interrupted_by_user'
    assert snap['operation']['interrupt_reason'] == 'voice_stop'
