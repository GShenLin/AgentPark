"""Desktop operations run in the main agent's normal tool/observation loop."""
from src.computer_use.fast_actor.runtime import dispatch_fast_task
from src.computer_use.realtime.contracts import LIVE_ALL_CONTROLS
from src.computer_use.runtime import dispatch
from src.computer_use.step_schema import batch_schema
from src.computer_use.timed_input import TIMED_HELP
from src.computer_use.watch_tools import (
    annotate_window_watch,
    read_window_watch,
    start_window_watch,
    steer_desktop_task,
)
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


def get_window_state(window=None, include_screenshot=True, include_text=False, max_elements=200, capture_mode='window',
                     include_related=True, settle_ms=200, settle_mode='smart', image_profile='fast', agent=None):
    return dispatch('get_window_state', {
        'window': window, 'include_screenshot': include_screenshot, 'include_text': include_text,
        'max_elements': max_elements, 'capture_mode': capture_mode, 'include_related': include_related,
        'settle_ms': settle_ms, 'settle_mode': settle_mode, 'image_profile': image_profile,
    }, agent)


def inspect_region(window=None, observation_id=None, x=None, y=None, width=240, height=240, grid_step=20,
                   coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('inspect_region', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'width': width, 'height': height, 'grid_step': grid_step,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def act_sequence(window=None, observation_id=None, steps=None, stop_on_window_change=True,
                 image_profile=None, settle_mode=None, settle_ms=None, include_related=None,
                 screenshotId=None, agent=None, *, include_history=False):
    payload = {
        'window': window, 'observation_id': observation_id, 'steps': steps,
        'include_history': include_history,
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


def click(window=None, observation_id=None, x=None, y=None, element_index=None, mouse_button='left', click_count=1,
          coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('click', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'element_index': element_index, 'mouse_button': mouse_button, 'click_count': click_count,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def drag(window=None, observation_id=None, from_x=None, from_y=None, to_x=None, to_y=None, duration_ms=250,
         coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('drag', {
        'window': window, 'observation_id': observation_id,
        'from_x': from_x, 'from_y': from_y, 'to_x': to_x, 'to_y': to_y,
        'duration_ms': duration_ms, 'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def scroll(window=None, observation_id=None, x=None, y=None, scrollY=0, scrollX=0,
           coordinate_space='image_pixels', screenshotId=None, agent=None):
    return dispatch('scroll', {
        'window': window, 'observation_id': observation_id, 'x': x, 'y': y,
        'scrollY': scrollY, 'scrollX': scrollX,
        'coordinate_space': coordinate_space, 'screenshotId': screenshotId,
    }, agent)


def press_key(window=None, observation_id=None, key=None, agent=None):
    return dispatch('press_key', {'window': window, 'observation_id': observation_id, 'key': key}, agent)


def type_text(window=None, observation_id=None, text=None, agent=None):
    return dispatch('type_text', {'window': window, 'observation_id': observation_id, 'text': text}, agent)


def set_value(window, observation_id, element_index, value, no_activate=False, agent=None):
    return dispatch('set_value', {'window': window, 'observation_id': observation_id,
                    'element_index': element_index, 'value': value, 'no_activate': bool(no_activate)}, agent)


def perform_secondary_action(window, observation_id, element_index, action, no_activate=False, agent=None):
    return dispatch('perform_secondary_action', {'window': window, 'observation_id': observation_id,
                    'element_index': element_index, 'action': action, 'no_activate': bool(no_activate)}, agent)


def start_desktop_task(
    goal,
    controls=None,
    window_hint='',
    max_steps=None,
    provider_id='',
    model='',
    mode='drive',
    scope='desktop',
    agent=None,
):
    return dispatch_fast_task(
        goal=goal,
        controls=controls,
        window_hint=window_hint,
        max_steps=max_steps,
        provider_id=provider_id,
        model=model,
        mode=mode,
        scope=scope,
        agent=agent,
    )


_WINDOW = {'type': 'object', 'description': 'Exact window object returned by list_windows/get_window; never invent identity fields.',
           'properties': {'id': {'type': 'integer'}, 'app': {'type': 'string'}, 'pid': {'type': 'integer'},
                          'process_started': {'type': 'string'}, 'title': {'type': 'string'},
                          'class_name': {'type': 'string'}, 'owner_id': {'type': 'integer'},
                          'thread_id': {'type': 'integer'}, 'is_foreground': {'type': 'boolean'},
                          'enabled': {'type': 'boolean'}, 'no_activate': {'type': 'boolean'},
                          'is_tool_window': {'type': 'boolean'}},
           'required': ['id', 'app', 'pid', 'process_started'], 'additionalProperties': False}
_OBSERVATION = {'type': 'string', 'description': 'Fresh per-window observation_id from get_window_state or the previous action result.'}
_COORDINATE = {'type': 'integer', 'minimum': 0, 'description': 'Pixel coordinate relative to screenshot (or native window pixels when coordinate_space="window_pixels").'}
_COORD_SPACE = {'type': 'string', 'enum': ['image_pixels', 'window_pixels'], 'default': 'image_pixels'}
_INDEX = {'type': 'integer', 'minimum': 0, 'description': 'Control index in the latest accessibility observation.'}
_IMAGE_ID = {'type': 'string', 'description': 'Optional screenshotId from the same observation.'}
_IMAGE_PROFILE = {'type': 'string', 'enum': ['fast', 'balanced', 'crisp'], 'default': 'fast',
                  'description': 'fast=max 1280px JPEG (default, lowest latency); balanced=max 1600px JPEG; crisp=native-resolution PNG.'}
_SETTLE_MODE = {'type': 'string', 'enum': ['smart', 'fixed', 'none'], 'default': 'smart'}
_INPUT = {'window': _WINDOW, 'observation_id': _OBSERVATION}
_VERIFY = ' Returns a refreshed screenshot/state and new observation IDs in the same call.'


def _declaration(name, description, properties, required):
    return {'type': 'function', 'function': {'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}}


list_windows_declaration = _declaration('list_windows', 'List visible Windows windows with exact identities and foreground state.', {}, [])
list_apps_declaration = _declaration('list_apps', 'List running and installed Start applications.', {}, [])
get_window_declaration = _declaration('get_window', 'Reacquire a window by its previously observed id.',
                                      {'id': {'type': 'integer'}, 'app': {'type': 'string'}}, ['id'])
launch_app_declaration = _declaration('launch_app', 'Launch an installed app id or process:<absolute.exe>.',
                                      {'app': {'type': 'string'}}, ['app'])
activate_window_declaration = _declaration('activate_window', 'Activate or restore the selected window and return a fresh screenshot/state.', {'window': _WINDOW}, ['window'])
get_window_state_declaration = _declaration('get_window_state',
    'Observe the full Windows desktop (when window is omitted) or a specific window. Keep default image_profile="fast". For multi-step UI or live games, call start_desktop_task directly.',
    {'window': _WINDOW, 'include_screenshot': {'type': 'boolean', 'default': True},
     'capture_mode': {'type': 'string', 'enum': ['window', 'visible_region'], 'default': 'window'},
     'include_related': {'oneOf': [{'type': 'boolean'}, {'type': 'string', 'enum': ['new_only']}], 'default': True},
     'settle_ms': {'type': 'integer', 'minimum': 0, 'maximum': 3000, 'default': 200},
     'settle_mode': _SETTLE_MODE, 'image_profile': _IMAGE_PROFILE,
     'include_text': {'type': 'boolean', 'default': False},
     'max_elements': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 200}}, [])
inspect_region_declaration = _declaration('inspect_region',
    'Capture a 1:1 native-pixel lossless PNG crop (max 640x640) with a window-pixel grid. Does not consume observation_id.',
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE,
     'width': {'type': 'integer', 'minimum': 16, 'maximum': 640, 'default': 240},
     'height': {'type': 'integer', 'minimum': 16, 'maximum': 640, 'default': 240},
     'grid_step': {'type': 'integer', 'minimum': 10, 'maximum': 100, 'default': 20},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['observation_id', 'x', 'y'])
act_sequence_declaration = _declaration('act_sequence',
    'Execute a single deterministic batch of UI or timed actions. ' + TIMED_HELP + _VERIFY,
    {**_INPUT, 'steps': batch_schema(allow_elements=True),
     'include_history': {'type': 'boolean', 'default': False},
     'stop_on_window_change': {'type': 'boolean', 'default': True},
     'image_profile': _IMAGE_PROFILE, 'settle_mode': _SETTLE_MODE,
     'settle_ms': {'type': 'integer', 'minimum': 0, 'maximum': 3000},
     'include_related': {'oneOf': [{'type': 'boolean'}, {'type': 'string', 'enum': ['new_only']}]},
     'screenshotId': _IMAGE_ID},
    ['observation_id', 'steps'])
click_declaration = _declaration('click', 'One-off click at a coordinate or element_index.' + _VERIFY,
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE, 'element_index': _INDEX,
     'mouse_button': {'type': 'string', 'enum': ['left', 'right', 'middle'], 'default': 'left'},
     'click_count': {'type': 'integer', 'minimum': 1, 'maximum': 3, 'default': 1},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID}, ['observation_id'])
drag_declaration = _declaration('drag', 'Drag with the left button across the observed target.' + _VERIFY,
    {**_INPUT, 'from_x': _COORDINATE, 'from_y': _COORDINATE, 'to_x': _COORDINATE, 'to_y': _COORDINATE,
     'duration_ms': {'type': 'integer', 'minimum': 50, 'default': 250},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['observation_id', 'from_x', 'from_y', 'to_x', 'to_y'])
scroll_declaration = _declaration('scroll', 'Scroll at a point on the observed target.' + _VERIFY,
    {**_INPUT, 'x': _COORDINATE, 'y': _COORDINATE, 'scrollY': {'type': 'integer', 'default': 0},
     'scrollX': {'type': 'integer', 'default': 0},
     'coordinate_space': _COORD_SPACE, 'screenshotId': _IMAGE_ID},
    ['observation_id', 'x', 'y'])
press_key_declaration = _declaration('press_key', 'Press a key or chord such as Return, Tab, Alt+Tab, Control_L+a.' + _VERIFY,
    {**_INPUT, 'key': {'type': 'string'}}, ['observation_id', 'key'])
type_text_declaration = _declaration('type_text', 'Type literal Unicode text into the active focus.' + _VERIFY,
    {**_INPUT, 'text': {'type': 'string', 'minLength': 1, 'maxLength': 4000}}, ['observation_id', 'text'])
set_value_declaration = _declaration('set_value', 'Replace an editable UIA control value. Set no_activate=true for background input.' + _VERIFY,
    {**_INPUT, 'element_index': _INDEX, 'value': {'type': 'string', 'maxLength': 4000},
     'no_activate': {'type': 'boolean', 'default': False}},
    ['window', 'observation_id', 'element_index', 'value'])
perform_secondary_action_declaration = _declaration('perform_secondary_action', 'Invoke a UIA control pattern.' + _VERIFY,
    {**_INPUT, 'element_index': _INDEX, 'action': {'type': 'string', 'enum': ['invoke', 'expand', 'collapse', 'select', 'toggle']},
     'no_activate': {'type': 'boolean', 'default': False}},
    ['window', 'observation_id', 'element_index', 'action'])

start_desktop_task_declaration = _declaration('start_desktop_task',
    'High-speed asynchronous visual controller for both live 3D/action games and multi-step desktop UI tasks. '
    'Delegate the complete goal directly without polling screenshots. Double-Esc stops input. '
    '1) Live games: pass controls="all" and window_hint (e.g. game title). Runs WGC capture + 125Hz input driver + fast vision loop. '
    '2) Desktop UI: omit controls for streaming batched UI execution (or mode="background" / mode="guide").',
    {'goal': {'type': 'string', 'minLength': 1, 'maxLength': 1000, 'description': 'Concrete visual goal and completion condition.'},
     'controls': {'anyOf': [
         {'type': 'string', 'enum': ['all']},
         {'type': 'array', 'minItems': 1, 'maxItems': len(LIVE_ALL_CONTROLS), 'uniqueItems': True,
          'items': {'type': 'string', 'enum': list(LIVE_ALL_CONTROLS)}}],
         'description': 'Pass "all" for live gameplay, or a restricted control list. Omit for desktop UI tasks.'},
     'window_hint': {'type': 'string', 'default': '', 'description': 'Window title or executable substring.'},
     'scope': {'type': 'string', 'enum': ['desktop', 'window'], 'default': 'desktop'},
     'mode': {'type': 'string', 'enum': ['drive', 'background', 'guide'], 'default': 'drive'},
     'max_steps': {'type': 'integer', 'minimum': 1, 'description': 'Optional decision budget (omit for project default).'},
     'provider_id': {'type': 'string', 'default': '', 'description': 'Optional vision provider override.'},
     'model': {'type': 'string', 'default': '', 'description': 'Optional vision model override.'}},
    ['goal'])

for _tool in (list_windows, list_apps, get_window, launch_app, activate_window, get_window_state,
              inspect_region, click, drag, scroll, press_key, type_text, set_value, perform_secondary_action):
    _tool.tool_timeout_seconds = 5
    _tool.tool_cooperative_cancellation = True

act_sequence.tool_timeout_seconds = 15
act_sequence.tool_cooperative_cancellation = True
start_desktop_task.tool_timeout_seconds = 320
start_desktop_task.tool_cooperative_cancellation = True
start_desktop_task.tool_exclusive_key = 'start_desktop_task'

_TASK_ID = {'type': 'string', 'minLength': 1, 'description': 'Exact task_id from this Agent run.'}
annotate_window_watch_declaration = _declaration('annotate_window_watch',
    'Draw click-through hints on the foreground watched window.',
    {'task_id': _TASK_ID, 'seq': {'type': 'integer', 'minimum': 1},
     'shapes': annotation_tool()['parameters']['properties']['shapes'],
     'duration_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 4}},
    ['task_id', 'seq', 'shapes'])
start_window_watch_declaration = _declaration('start_window_watch',
    'Start a bounded read-only exact-window watch without focus or input.',
    {'window': _WINDOW,
     'control_windows': {'type': 'array', 'maxItems': 7, 'items': _WINDOW},
     'fps': {'type': 'integer', 'minimum': 1, 'maximum': 15, 'default': 5},
     'duration_sec': {'type': 'integer', 'minimum': 5, 'maximum': 300, 'default': 60},
     'retention_sec': {'type': 'integer', 'minimum': 1, 'maximum': 60, 'default': 30},
     'question': {'type': 'string', 'maxLength': 500, 'default': ''},
     'review_interval_sec': {'type': 'integer', 'minimum': 2, 'maximum': 60, 'default': 5},
     'max_reviews': {'type': 'integer', 'minimum': 1, 'maximum': 12, 'default': 4}}, ['window'])
read_window_watch_declaration = _declaration('read_window_watch',
    'Read live watch metrics/reviews or sample frames.',
    {'task_id': _TASK_ID, 'seconds': {'type': 'integer', 'minimum': 1, 'maximum': 60, 'default': 5},
     'end_seq': {'type': 'integer', 'minimum': 0, 'default': 0},
     'limit': {'type': 'integer', 'minimum': 0, 'maximum': 4, 'default': 0},
     'keyframes': {'type': 'boolean', 'default': False}, 'export': {'type': 'boolean', 'default': False},
     'wait_for': {'type': 'string', 'enum': ['none', 'frame', 'review', 'finding'], 'default': 'none'},
     'after': {'type': 'integer', 'minimum': 0, 'default': 0},
     'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 30, 'default': 10}}, ['task_id'])
steer_desktop_task_declaration = _declaration('steer_desktop_task',
    'Relay a live user instruction to a running start_desktop_task or active window watch.',
    {'task_id': _TASK_ID, 'instruction': {'type': 'string', 'minLength': 1, 'maxLength': 500}},
    ['task_id', 'instruction'])
