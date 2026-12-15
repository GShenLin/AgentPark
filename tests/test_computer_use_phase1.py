import base64
import io
import json

import pytest
from PIL import Image

from src.computer_use.contracts import ComputerUseError, PointerFeedback, PointerPoint
from src.computer_use.frame_diff import downscale_luma, smart_settle_capture
from src.computer_use.service import ComputerUseService
from src.tool.tool_result_processing import process_tool_result_outcome


ROOT = {'id': 10, 'app': 'process:C:\\app.exe', 'pid': 100, 'process_started': 'now', 'title': 'App'}


class HiDpiScene:
    def __init__(self, width=1920, height=1080):
        self.rect = (100, 50, 100 + width, 50 + height)
        self.width = width
        self.height = height
        self.frames = [Image.new('RGB', (width, height), '#102030')]
        self.frame_idx = 0
        self.popups = []
        self.dispatched = []
        self.fail_on_step = None

    def list_windows(self):
        return [ROOT.copy(), *self.popups]

    def resolve(self, window):
        if window['id'] == 10:
            return ROOT.copy()
        for p in self.popups:
            if p['id'] == window['id']:
                return p.copy()
        raise ComputerUseError('Window closed')

    def rectangle(self, window):
        if window['id'] == 10:
            return self.rect
        return (200, 200, 500, 400)

    def observe(self, window, include_text, max_elements, cancel):
        return {
            'elements': [],
            'focus': [1],
            'native_focus': {'focus_id': window['id']},
            'related_windows': list(self.popups),
            'transient_windows': list(self.popups),
        }

    def capture(self, window, cancel, mode):
        if window['id'] != 10:
            return Image.new('RGB', (300, 200), '#405060')
        idx = min(self.frame_idx, len(self.frames) - 1)
        self.frame_idx += 1
        return self.frames[idx].copy()

    def act(self, action, window, observation, args, cancel):
        step_no = len(self.dispatched)
        self.dispatched.append((action, dict(args)))
        if self.fail_on_step == step_no:
            raise ComputerUseError('simulated step failure')
        if action in ('click', 'move', 'scroll'):
            return PointerFeedback((PointerPoint(action, self.rect[0] + args['x'], self.rect[1] + args['y']),))
        return None


def test_fast_profile_downscales_and_maps_coordinates_back_to_window_pixels():
    scene = HiDpiScene(1920, 1080)
    service = ComputerUseService(scene)
    state = service.call('get_window_state', 'agent', {'window': ROOT, 'settle_ms': 0})

    assert state['image_profile'] == 'fast'
    assert state['mime_type'] == 'image/jpeg'
    assert (state['width'], state['height']) == (1280, 720)
    assert (state['window_width'], state['window_height']) == (1920, 1080)
    assert state['coordinate_space'] == 'image_pixels'

    after = service.call('click', 'agent', {
        'window': ROOT, 'observation_id': state['observation_id'], 'x': 640, 'y': 360,
    })
    action, args = scene.dispatched[0]
    assert action == 'click'
    assert abs(args['x'] - 960) <= 1
    assert abs(args['y'] - 540) <= 1
    overlay = after['screenshots'][0]['action_overlay']
    assert overlay['coordinate_space'] == 'image_pixels'
    assert abs(overlay['points'][0]['x'] - 640) <= 1
    assert abs(overlay['points'][0]['y'] - 360) <= 1


def test_inspect_region_returns_native_1to1_png_and_preserves_observation():
    scene = HiDpiScene(1920, 1080)
    service = ComputerUseService(scene)
    state = service.call('get_window_state', 'agent', {'window': ROOT, 'settle_ms': 0})

    roi_res = service.call('inspect_region', 'agent', {
        'window': ROOT, 'observation_id': state['observation_id'],
        'x': 600, 'y': 300, 'width': 200, 'height': 160,
    })
    assert roi_res['kind'] == 'computer_use_roi'
    assert roi_res['observation_consumed'] is False
    assert roi_res['roi']['mime_type'] == 'image/png'
    assert roi_res['roi']['coordinate_space'] == 'window_pixels'
    assert abs(roi_res['roi']['origin_x'] - 900) <= 1
    assert abs(roi_res['roi']['origin_y'] - 450) <= 1

    processed = process_tool_result_outcome(json.dumps({'status': 'success', **roi_res}))
    assert len(processed.images) == 1
    img = Image.open(io.BytesIO(base64.b64decode(processed.images[0]['base64'])))
    assert img.size == (roi_res['roi']['width'], roi_res['roi']['height'])
    assert '<base64_image_data_truncated>' in processed.cleaned_result

    # Observation must still be usable with window_pixels coordinates directly from the ROI grid.
    service.call('click', 'agent', {
        'window': ROOT, 'observation_id': state['observation_id'],
        'x': 942, 'y': 488, 'coordinate_space': 'window_pixels',
    })
    assert scene.dispatched[0][1]['x'] == 942
    assert scene.dispatched[0][1]['y'] == 488


def test_act_sequence_executes_batch_and_stops_cleanly_on_mid_step_error():
    scene = HiDpiScene(800, 600)
    service = ComputerUseService(scene)
    state = service.call('get_window_state', 'agent', {'window': ROOT, 'settle_ms': 0})

    res = service.call('act_sequence', 'agent', {
        'window': ROOT,
        'observation_id': state['observation_id'],
        'steps': [
            {'action': 'click', 'x': 100, 'y': 120},
            {'action': 'type_text', 'text': 'hello'},
            {'action': 'press_key', 'key': 'Return'},
        ],
    })
    assert res['completed_steps'] == 3
    assert res['total_steps'] == 3
    assert res['stopped_at_step'] is None
    assert [a for a, _ in scene.dispatched] == ['click', 'type_text', 'press_key']

    scene.dispatched.clear()
    scene.fail_on_step = 1
    partial = service.call('act_sequence', 'agent', {
        'window': ROOT,
        'observation_id': res['observation_id'],
        'steps': [
            {'action': 'click', 'x': 50, 'y': 60},
            {'action': 'type_text', 'text': 'boom'},
            {'action': 'press_key', 'key': 'Return'},
        ],
    })
    assert partial['completed_steps'] == 1
    assert partial['stopped_at_step'] == 1
    assert 'simulated step failure' in partial['stop_reason']
    assert partial['observation_available'] is True


def test_smart_settle_detects_reaction_then_stabilization(monkeypatch):
    from src.computer_use import frame_diff

    now = [0.0]

    def fake_sleep(sec, cancel):
        now[0] += sec

    monkeypatch.setattr(frame_diff, 'sleep_with_cancel', fake_sleep)

    pre = downscale_luma(Image.new('RGB', (200, 120), (10, 10, 10)))
    seq = [
        Image.new('RGB', (200, 120), (10, 10, 10)),    # initial unchanged
        Image.new('RGB', (200, 120), (120, 120, 120)), # UI reacted
        Image.new('RGB', (200, 120), (200, 200, 200)), # still animating
        Image.new('RGB', (200, 120), (200, 200, 200)), # stable 1
        Image.new('RGB', (200, 120), (200, 200, 200)), # stable 2 -> return!
    ]
    calls = [0]

    def grab():
        img = seq[min(calls[0], len(seq) - 1)]
        calls[0] += 1
        return img

    img, settled_by, elapsed = smart_settle_capture(
        grab, None, pre_thumbnail=pre, max_settle_ms=600, poll_ms=35, clock=lambda: now[0],
    )
    assert settled_by == 'frame_stable'
    assert calls[0] == 5
    assert elapsed < 250
    assert img.getpixel((0, 0)) == (200, 200, 200)


def test_include_related_new_only_captures_only_newly_opened_popups():
    scene = HiDpiScene(800, 600)
    old_popup = {**ROOT, 'id': 20, 'title': '', 'is_tool_window': True}
    new_popup = {**ROOT, 'id': 21, 'title': '', 'is_tool_window': True}
    scene.popups = [old_popup]
    service = ComputerUseService(scene)

    before = service.call('get_window_state', 'agent', {
        'window': ROOT, 'settle_ms': 0, 'include_related': 'new_only',
    })
    # Initial observation has no previous transient IDs, so old_popup is new.
    assert len(before['screenshots']) == 2

    # Without any new popup, post-action capture only captures primary window.
    after_same = service.call('click', 'agent', {
        'window': ROOT, 'observation_id': before['observation_id'], 'x': 10, 'y': 10,
    })
    assert len(after_same['screenshots']) == 1

    # When a new popup opens during action, only the new popup is attached.
    orig_act = scene.act
    def open_popup(*args):
        scene.popups.append(new_popup)
        return orig_act(*args)
    scene.act = open_popup
    after_new = service.call('click', 'agent', {
        'window': ROOT, 'observation_id': after_same['observation_id'], 'x': 10, 'y': 10,
    })
    assert [s['window']['id'] for s in after_new['screenshots']] == [10, 21]
