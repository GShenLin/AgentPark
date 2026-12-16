"""Single wire contract for desktop and fast-actor batches. No field guessing."""
from __future__ import annotations

from jsonschema import Draft202012Validator

from .contracts import ComputerUseError
from .timed_input import HOLD_KEYS, TIMED_FIELDS


def _int(lo: int, hi: int | None = None):
    field = {'type': 'integer', 'minimum': lo}
    if hi is not None:
        field['maximum'] = hi
    return field


def _step(action, required, **fields):
    return {'type': 'object', 'additionalProperties': False,
            'properties': {'action': {'type': 'string', 'enum': [action]}, **fields},
            'required': ['action', *required]}


def movement_steps(keys, *, allow_turn: bool):
    variants = []
    if keys:
        variants.append(_step('hold_key', ('key', 'duration_ms'), at_ms=TIMED_FIELDS['at_ms'],
                              duration_ms=TIMED_FIELDS['duration_ms'], key={'type': 'string', 'enum': list(keys)}))
    if allow_turn:
        variants.append(_step('move_relative', ('dx', 'dy'), **TIMED_FIELDS))
    return variants


def batch_schema(*, allow_elements: bool):
    """A sequence has one clock. UI waits cannot get mixed into the edge scheduler."""
    coord = _int(0)
    space = {'type': 'string', 'enum': ['image_pixels', 'window_pixels']}
    point = dict(x=coord, y=coord, coordinate_space=space)
    click = dict(mouse_button={'type': 'string', 'enum': ['left', 'right', 'middle']},
                 click_count=_int(1, 3))
    duration = _int(50)
    ui = [
        _step('click', ('x', 'y'), **point, **click),
        _step('move', ('x', 'y'), **point, duration_ms=duration),
        _step('drag', ('from_x', 'from_y', 'to_x', 'to_y'), from_x=coord, from_y=coord,
              to_x=coord, to_y=coord, duration_ms=duration, coordinate_space=space),
        _step('scroll', ('x', 'y'), **point, scrollX=_int(-12000, 12000), scrollY=_int(-12000, 12000)),
        _step('type_text', ('text',), text={'type': 'string', 'minLength': 1, 'maxLength': 4000}),
        _step('press_key', ('key',), key={'type': 'string', 'minLength': 1}),
        _step('wait', ('ms',), ms=_int(10)),
    ]
    if allow_elements:
        ui.append(_step('click', ('element_index',), element_index=coord, **click))
    at = TIMED_FIELDS['at_ms']
    timed = [
        *movement_steps(HOLD_KEYS, allow_turn=True),
        _step('hold_mouse', ('mouse_button', 'duration_ms', 'area'), at_ms=at,
              mouse_button={'type': 'string', 'enum': ['left', 'right']}, duration_ms=duration,
              area={'type': 'object', 'additionalProperties': False,
                    'properties': dict(x=coord, y=coord, width=_int(12, 2048), height=_int(12, 2048)),
                    'required': ['x', 'y', 'width', 'height']}),
    ]
    return {'anyOf': [{'type': 'array', 'minItems': 1,
                       'items': {'anyOf': variants}} for variants in (ui, timed)]}


def background_uia_schema():
    """Non-intrusive UIA-only actions that run without moving the pointer or stealing foreground focus."""
    coord = _int(0)
    variants = [
        _step('set_value', ('element_index', 'value'), element_index=coord,
              value={'type': 'string', 'maxLength': 4000}),
        _step('perform_secondary_action', ('element_index', 'secondary_action'), element_index=coord,
              secondary_action={'type': 'string', 'enum': ['invoke', 'expand', 'collapse', 'select', 'toggle']}),
    ]
    return {'type': 'array', 'minItems': 1, 'items': {'anyOf': variants}}


_ACTOR_BATCH = Draft202012Validator(batch_schema(allow_elements=False))
_BACKGROUND_BATCH = Draft202012Validator(background_uia_schema())


def check_actor_steps(steps, image_size):
    """Validate only protocol errors here; never retry a service/dispatch failure."""
    from .timed_input import TIMED_ACTIONS, compile_timeline
    if not _ACTOR_BATCH.is_valid(steps):
        raise ComputerUseError('Use a non-empty batch of UI steps OR timed actions. No duration_ms on click or press_key; '
                               'use hold_mouse with area, or hold_key. No extra or null fields.')
    if steps[0]['action'] in TIMED_ACTIONS:
        compile_timeline(steps, image_size=image_size)
        return True
    return False


def check_background_steps(steps):
    """Validate non-intrusive background UIA steps strictly."""
    if not _BACKGROUND_BATCH.is_valid(steps):
        raise ComputerUseError('Background mode accepts only UIA set_value or perform_secondary_action steps with element_index.')
    return [
        (
            {
                'action': 'perform_secondary_action',
                'element_index': step['element_index'],
                'secondary_action': step['secondary_action'],
                'no_activate': True,
            }
            if step['action'] == 'perform_secondary_action'
            else {
                'action': 'set_value',
                'element_index': step['element_index'],
                'value': step['value'],
                'no_activate': True,
            }
        )
        for step in steps
    ]
