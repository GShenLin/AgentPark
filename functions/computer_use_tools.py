"""Desktop operations run in the main agent's normal tool/observation loop."""
from src.computer_use.fast_actor.runtime import dispatch_fast_task
from src.computer_use.runtime import dispatch
from src.computer_use.watch_tools import start_window_watch, read_window_watch, steer_desktop_task, annotate_window_watch
from src.desktop_annotations.contracts import annotation_tool


def list_windows(agent=None):
    return dispatch('list_windows', {}, agent)


def list_apps(agent=None):
    return dispatch('list_apps', {}, agent)


def get_window(id, app=None, agent=None):
    return dispatch('get_window', {'id': id, 'app': app}, agent)


def launch_app(app, agent=None):
    return dispatch('launch_app', {'app': app}, agent)


def activate_window(window, agent=None):
    return dispatch('activate_window', {'window': window}, agent)


def get_window_state(window, include_screenshot=True, include_text=False, max_elements=200, capture_mode='window',
                     include_related=True, settle_ms=200, settle_mode='smart', image_profile='fast', agent=None):
    return dispatch('get_window_state', {
        'window': window, 'include_screenshot': include_screenshot, 'include_text': include_text,
        'max_elements': max_elements, 'capture_mode': capture_mode, 'include_related': include_related,
        'settle_ms': settle_ms, 'settle_mode': settle_mode, 'image_profile': image_profile,
    }, agent)


def inspect_region(window, observation_id, x, y, width=240, height=240, grid_step=20,
                   coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('inspect_region', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'width': width, 'height': height, 'grid_step': grid_step,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def act_sequence(window, observation_id, steps, stop_on_window_change=True,
                 image_profile=None, settle_mode=None, settle_ms=None, include_related=None,
                 screenshotId=None, agent=None):
    payload = {
        'window': window, 'observation_id': observation_id, 'steps': steps,
        'stop_on_window_change': stop_on_window_change, 'screenshotId': screenshotId,
    }
    if image_profile is not None:
        payload['image_profile'] = image_profile
    if settle_mode is not None:
        payload['settle_mode'] = settle_mode
    if settle_ms is not None:
        payload['settle_ms'] = settle_ms
    if include_related is not None:
        payload['include_related'] = include_related
    return dispatch('act_sequence', payload, agent)


def click(window, observation_id, x=None, y=None, element_index=None, mouse_button='left', click_count=1,
          coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('click', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'element_index': element_index, 'mouse_button': mouse_button, 'click_count': click_count,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def drag(window, observation_id, from_x, from_y, to_x, to_y, duration_ms=250,
         coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('drag', {
        'window': window, 'observation_id': observation_id,
        'from_x': from_x, 'from_y': from_y, 'to_x': to_x, 'to_y': to_y,
        'duration_ms': duration_ms, 'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def scroll(window, observation_id, x, y, scrollY=0, scrollX=0,
           coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('scroll', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'scrollY': scrollY, 'scrollX': scrollX,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def press_key(window, observation_id, key, agent=None):
    return dispatch('press_key', {'window': window, 'observation_id': observation_id, 'key': key}, agent)


def type_text(window, observation_id, text, agent=None):
    return dispatch('type_text', {'window': window, 'observation_id': observation_id, 'text': text}, agent)


def set_value(window, observation_id, element_index, value, agent=None):
    return dispatch('set_value', {'window': window, 'observation_id': observation_id,
                    'element_index': element_index, 'value': value}, agent)


def perform_secondary_action(window, observation_id, element_index, action, agent=None):
    return dispatch('perform_secondary_action', {'window': window, 'observation_id': observation_id,
                    'element_index': element_index, 'action': action}, agent)


def run_desktop_task(goal, window_hint='', max_steps=12, timeout_sec=90, provider_id='', model='', background=False, agent=None):
    return dispatch_fast_task(
        goal=goal, window_hint=window_hint, max_steps=max_steps,
        timeout_sec=timeout_sec, provider_id=provider_id, model=model, background=background, agent=agent,
    )


_WINDOW = {'type': 'object', 'description': 'Exact window object returned by list_windows/get_window; never invent identity fields.',
           'properties': {'id': {'type': 'integer'}, 'app': {'type': 'string'}, 'pid': {'type': 'integer'},
                          'process_started': {'type': 'string'}, 'title': {'type': 'string'},
                          'class_name': {'type': 'string'}, 'owner_id': {'type': 'integer'},
                          'thread_id': {'type': 'integer'}, 'is_foreground': {'type': 'boolean'},
                          'enabled': {'type': 'boolean'}, 'no_activate': {'type': 'boolean'},
                          'is_tool_window': {'type': 'boolean'}},
           'required': ['id', 'app', 'pid', 'process_started'], 'additionalProperties': False}
_OBSERVATION = {'type': 'string', 'description': 'Fresh per-window observation_id from get_window_state or the previous action result. Every input consumes all prior observations; successful refresh supplies new ones.'}
_COORDINATE = {'type': 'integer', 'minimum': 0, 'description': 'Pixel coordinate relative to the returned screenshot (or native window pixels when coordinate_space="window_pixels").'}
_COORD_SPACE = {'type': 'string', 'enum': ['image_pixels', 'window_pixels'], 'default': 'image_pixels',
                'description': 'Use image_pixels (default) for coordinates read from full screenshots, or window_pixels for coordinates read from inspect_region.'}
_INDEX = {'type': 'integer', 'minimum': 0, 'description': 'Control index in the latest accessibility observation.'}
_IMAGE_ID = {'type': 'string', 'description': 'Optional screenshotId from the same observation.'}
_IMAGE_PROFILE = {'type': 'string', 'enum': ['fast', 'balanced', 'crisp'], 'default': 'fast',
                  'description': 'fast=max 1280px JPEG (default, lowest latency); balanced=max 1600px JPEG; crisp=native-resolution PNG.'}
_SETTLE_MODE = {'type': 'string', 'enum': ['smart', 'fixed', 'none'], 'default': 'smart',
                'description': 'smart=adaptive frame-diff settle up to settle_ms; fixed=sleep settle_ms; none=immediate capture.'}
_INPUT = {'window': _WINDOW, 'observation_id': _OBSERVATION}
_VERIFY = ' This action returns a refreshed screenshot/state and new observation IDs in the same call. Pointer actions mark dispatched points with X (drag: start/end) and a 10-pixel-per-tick ruler. Compare with the intended target to assess error; a marker is not proof of a hit. Inspect that result before deciding the next action; do not request an identical screenshot unnecessarily. If post_action_observation fails, input was already sent: observe before retrying, never blindly repeat.'


def _declaration(name, description, properties, required):
    return {'type': 'function', 'function': {'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}}


list_windows_declaration = _declaration('list_windows', 'List visible Windows windows, including untitled popups, with exact identities, class, owner and foreground state. An empty title is valid. Select a unique target before reading or acting.', {}, [])
list_apps_declaration = _declaration('list_apps', 'List running applications and installed Start applications. Use the returned app id with launch_app.', {}, [])
get_window_declaration = _declaration('get_window', 'Reacquire a current window by a previously observed id, optionally matching its app.',
                                    {'id': {'type': 'integer'}, 'app': {'type': 'string'}}, ['id'])
launch_app_declaration = _declaration('launch_app', 'Launch an installed app id or process:<absolute.exe>. Then list_windows and select its actual window.',
                                    {'app': {'type': 'string'}}, ['app'])
activate_window_declaration = _declaration('activate_window', 'Activate or restore the selected window and return a fresh screenshot/state. Inspect it before acting.', {'window': _WINDOW}, ['window'])
get_window_state_declaration = _declaration('get_window_state',
    'Observe a selected window and related transient windows, each with its own image, window identity and observation_id. Defaults to image_profile="fast" (max 1280px JPEG) and settle_mode="smart" (adaptive frame-diff settling). Use inspect_region for 1:1 native-pixel zoom on dense or custom-drawn UI.',
    {'window': _WINDOW, 'include_screenshot': {'type': 'boolean', 'default': True},
     'capture_mode': {'type': 'string', 'enum': ['window', 'visible_region'], 'default': 'window',
                      'description': 'window captures this HWND. For tool windows/popups unsupported by PrintWindow, explicitly select visible_region.'},
     'include_related': {'oneOf': [{'type': 'boolean'}, {'type': 'string', 'enum': ['new_only']}], 'default': True,
                         'description': 'True captures up to 3 transient windows; "new_only" captures only newly appeared popups after actions; False captures only the primary window.'},
     'settle_ms': {'type': 'integer', 'minimum': 0, 'maximum': 3000, 'default': 200,
                   'description': 'Max settle budget in ms (adaptive early exit in smart mode; fixed delay in fixed mode).'},
     'settle_mode': _SETTLE_MODE,
     'image_profile': _IMAGE_PROFILE,
     'include_text': {'type': 'boolean', 'default': False}, 'max_elements': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 200}}, ['window'])
inspect_region_declaration = _declaration('inspect_region',
    'Capture a 1:1 native-pixel lossless PNG crop of a sub-region (max 640x640) overlaid with an exact window-pixel coordinate grid. Does NOT consume observation_id. Ideal for small icons, timelines, games, and custom Canvas UI.',
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE,
     'width': {'type': 'integer', 'minimum': 16, 'maximum': 640, 'default': 240},
     'height': {'type': 'integer', 'minimum': 16, 'maximum': 640, 'default': 240},
     'grid_step': {'type': 'integer', 'minimum': 10, 'maximum': 100, 'default': 20},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['window', 'observation_id', 'x', 'y'])
act_sequence_declaration = _declaration('act_sequence',
    'Execute 1 to 8 short atomic UI steps in a single round-trip (e.g., click input box -> press_key Control_L+a -> type_text -> press_key Return) with per-step window/focus/human-override guards. Halts immediately on any guard failure and returns completed_steps + fresh observation.' + _VERIFY,
    {**_INPUT,
     'steps': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': {
         'type': 'object',
         'properties': {
             'action': {'type': 'string', 'enum': ['click', 'move', 'drag', 'scroll', 'type_text', 'press_key', 'wait']},
             'x': _COORDINATE, 'y': _COORDINATE, 'element_index': _INDEX,
             'from_x': _COORDINATE, 'from_y': _COORDINATE, 'to_x': _COORDINATE, 'to_y': _COORDINATE,
             'mouse_button': {'type': 'string', 'enum': ['left', 'right', 'middle']},
             'click_count': {'type': 'integer', 'minimum': 1, 'maximum': 3},
             'duration_ms': {'type': 'integer', 'minimum': 50, 'maximum': 5000},
             'scrollY': {'type': 'integer'}, 'scrollX': {'type': 'integer'},
             'text': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
             'key': {'type': 'string'},
             'ms': {'type': 'integer', 'minimum': 10, 'maximum': 1500},
             'coordinate_space': _COORD_SPACE,
         },
         'required': ['action'], 'additionalProperties': False,
     }},
     'stop_on_window_change': {'type': 'boolean', 'default': True},
     'image_profile': _IMAGE_PROFILE, 'settle_mode': _SETTLE_MODE,
     'settle_ms': {'type': 'integer', 'minimum': 0, 'maximum': 3000},
     'include_related': {'oneOf': [{'type': 'boolean'}, {'type': 'string', 'enum': ['new_only']}]},
     'screenshotId': _IMAGE_ID},
    ['window', 'observation_id', 'steps'])
click_declaration = _declaration('click', 'Click one current control by element_index or an observed screenshot coordinate. Choose exactly one targeting form.' + _VERIFY,
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE, 'element_index': _INDEX,
     'mouse_button': {'type': 'string', 'enum': ['left', 'right', 'middle'], 'default': 'left'},
     'click_count': {'type': 'integer', 'minimum': 1, 'maximum': 3, 'default': 1},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID}, ['window', 'observation_id'])
drag_declaration = _declaration('drag', 'Drag inside the selected window with the left button; cancellation releases the button.' + _VERIFY,
    {**_INPUT, 'from_x': _COORDINATE, 'from_y': _COORDINATE, 'to_x': _COORDINATE, 'to_y': _COORDINATE,
     'duration_ms': {'type': 'integer', 'minimum': 50, 'maximum': 5000, 'default': 250},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['window', 'observation_id', 'from_x', 'from_y', 'to_x', 'to_y'])
scroll_declaration = _declaration('scroll', 'Scroll at a point in the window. Deltas are Windows wheel units (120 = one notch); positive Y is down, positive X is right.' + _VERIFY,
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE, 'scrollY': {'type': 'integer', 'default': 0},
     'scrollX': {'type': 'integer', 'default': 0}, 'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['window', 'observation_id', 'x', 'y'])
press_key_declaration = _declaration('press_key', 'Press a key or chord such as Return, Tab, Control_L+a or Control_L+Shift_L+s. Requires unchanged observed keyboard focus.' + _VERIFY,
    {**_INPUT, 'key': {'type': 'string'}}, ['window', 'observation_id', 'key'])
type_text_declaration = _declaration('type_text', 'Type literal Unicode text (including Chinese) into the unchanged observed focus. Select the editor, observe focus, then type; no shortcut parsing.' + _VERIFY,
    {**_INPUT, 'text': {'type': 'string', 'minLength': 1, 'maxLength': 4000}}, ['window', 'observation_id', 'text'])
set_value_declaration = _declaration('set_value', 'Replace an observed editable control value using UI Automation and verify its value.' + _VERIFY,
    {**_INPUT, 'element_index': _INDEX, 'value': {'type': 'string', 'maxLength': 4000}}, ['window', 'observation_id', 'element_index', 'value'])
perform_secondary_action_declaration = _declaration('perform_secondary_action', 'Invoke a supported UI Automation pattern on an observed control.' + _VERIFY,
    {**_INPUT, 'element_index': _INDEX, 'action': {'type': 'string', 'enum': ['invoke', 'expand', 'collapse', 'select', 'toggle']}},
    ['window', 'observation_id', 'element_index', 'action'])
run_desktop_task_declaration = _declaration('run_desktop_task',
    'Delegate a multi-step desktop UI sub-goal to FastDesktopActor (fast-brain visual closed loop using batched actions, smart frame-diff settling, 1:1 ROI zoom, live HUD stop pill, and instant double-Esc/mouse human override). Returns concise summary, execution trace, and final verified screenshot without polluting main conversation context.',
    {'goal': {'type': 'string', 'minLength': 1, 'maxLength': 1000, 'description': 'Concrete visual desktop sub-goal to complete.'},
     'window_hint': {'type': 'string', 'default': '', 'description': 'Optional window title or executable substring to focus initially.'},
     'background': {'type': 'boolean', 'default': False, 'description': 'Return a running task_id for steering and cancellation. Still controls the physical desktop. Wait for completion before any other desktop operation.'},
     'max_steps': {'type': 'integer', 'minimum': 1, 'maximum': 25, 'default': 12},
     'timeout_sec': {'type': 'integer', 'minimum': 10, 'maximum': 300, 'default': 90},
     'provider_id': {'type': 'string', 'default': '', 'description': 'Optional model provider override (defaults to GPT_GSL).'},
     'model': {'type': 'string', 'default': '', 'description': 'Optional vision model override (defaults to gpt-6.1-terra).'}},
    ['goal'])

for _tool in (list_windows, list_apps, get_window, launch_app, activate_window, get_window_state,
              inspect_region, click, drag, scroll, press_key, type_text, set_value, perform_secondary_action):
    _tool.tool_timeout_seconds = 5
    _tool.tool_cooperative_cancellation = True

act_sequence.tool_timeout_seconds = 15
act_sequence.tool_cooperative_cancellation = True
run_desktop_task.tool_timeout_seconds = 120
run_desktop_task.tool_cooperative_cancellation = True

_TASK_ID = {'type': 'string', 'minLength': 1, 'description': 'Exact task_id from this Agent run.'}
annotate_window_watch_declaration = _declaration('annotate_window_watch',
    'With permission, draw click-through hints on the foreground watched window. Use a recent retained seq; '
    'coordinates normalized 0..1 relative to that window. Ellipse x,y is top left. Empty shapes clears. Static, not tracking.',
    {'task_id': _TASK_ID, 'seq': {'type': 'integer', 'minimum': 1},
     'shapes': annotation_tool()['parameters']['properties']['shapes'],
     'duration_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 4}},
    ['task_id', 'seq', 'shapes'])
start_window_watch_declaration = _declaration('start_window_watch',
    'Start a bounded read-only exact-window watch, without focus or input. Returns running task_id after first frame. '
    'Use read_window_watch while running, stop_tool_task to stop, wait_tool_task for final report. '
    'Local buffer only by default. Only with user permission, set question to send sampled frames to GPT_GSL for asynchronous reviews.',
    {'window': _WINDOW,
     'fps': {'type': 'integer', 'minimum': 1, 'maximum': 15, 'default': 5},
     'duration_sec': {'type': 'integer', 'minimum': 5, 'maximum': 300, 'default': 60},
     'retention_sec': {'type': 'integer', 'minimum': 1, 'maximum': 60, 'default': 30},
     'question': {'type': 'string', 'maxLength': 500, 'default': ''},
     'review_interval_sec': {'type': 'integer', 'minimum': 2, 'maximum': 60, 'default': 5},
     'max_reviews': {'type': 'integer', 'minimum': 1, 'maximum': 12, 'default': 4}}, ['window'])
read_window_watch_declaration = _declaration('read_window_watch',
    'Read live metrics/reviews; optionally wait for a frame/review/finding past cursor after. '
    'limit > 0 sends historical images to the main model (never input credentials); limit=1 latest, end_seq=0 latest. '
    'Only with explicit permission, export=true saves the interval as a local JPEG/JSON ZIP. Buffer expires on stop.',
    {'task_id': _TASK_ID, 'seconds': {'type': 'integer', 'minimum': 1, 'maximum': 60, 'default': 5},
     'end_seq': {'type': 'integer', 'minimum': 0, 'default': 0},
     'limit': {'type': 'integer', 'minimum': 0, 'maximum': 4, 'default': 0},
     'keyframes': {'type': 'boolean', 'default': False}, 'export': {'type': 'boolean', 'default': False},
     'wait_for': {'type': 'string', 'enum': ['none', 'frame', 'review', 'finding'], 'default': 'none'},
     'after': {'type': 'integer', 'minimum': 0, 'default': 0, 'description': 'Frame sequence for frame; number of prior reviews for review/finding.'},
     'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 30, 'default': 10}}, ['task_id'])
steer_desktop_task_declaration = _declaration('steer_desktop_task',
    'Relay a new user instruction to a running run_desktop_task, or change an already-enabled watch review question. '
    'Cannot enable review or grant control. For Stop use stop_tool_task instead.',
    {'task_id': _TASK_ID, 'instruction': {'type': 'string', 'minLength': 1, 'maxLength': 500}},
    ['task_id', 'instruction'])
