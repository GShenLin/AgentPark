"""Control-scoped wire schema assembly for live_game decisions."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache

from ..realtime.drive import Drive
from ..realtime.action_space import LIVE_ALL_KEYS
from ..realtime.key_prompt import LETTERS
from ..realtime.policy import inline_schema
from ..realtime.short_horizon import Trial
from .live_memory import Recall


_TOP_LEVEL_SIBLING_ORDER = (
    'defer_guard', 'guard', 'on_loss', 'intercept', 'reuse_intercept',
    'arm_now', 'reserve_cues', 'reuse_cues', 'move_counters',
    'adopt_counters', 'keep_trigger', 'if_obstructed', 'trial', 'recall', 'alternate_exits',
)


def _drive_placement_description(top_props: dict, drive_props: dict) -> str:
    contents = ['view']
    if drive_props.get('keys', {}).get('maxItems') != 0:
        contents.append('keys')
    if 'chunk' in drive_props:
        contents.append('chunk')
    if 'cues' in drive_props:
        contents.append('cues')
    if 'yaw' in drive_props or 'aim_x' in drive_props:
        contents.append('camera')
    siblings = [name for name in _TOP_LEVEL_SIBLING_ORDER if name in top_props]
    if siblings:
        placement = (
            f'NEVER nest {", ".join(siblings)} inside drive — '
            'place them at TOP LEVEL alongside kind and drive.'
        )
    else:
        placement = (
            'NEVER nest top-level decision options inside drive — '
            'keep them at TOP LEVEL alongside kind and drive.'
        )
    local_notes: list[str] = []
    if 'chunk' in drive_props:
        local_notes.append('put preempt_movement inside drive.chunk')
    if 'observe_motion' in drive_props:
        local_notes.append('put observe_motion inside drive')
    local_hint = f' Keep drive-local options inside drive ({"; ".join(local_notes)}).' if local_notes else ''
    return f'Drive controls ONLY ({"/".join(contents)} and drive-local fields). {placement}{local_hint}'


def _object_branch(node: dict) -> dict | None:
    if not isinstance(node, dict):
        return None
    if isinstance(node.get('properties'), dict):
        return node
    for branch in node.get('anyOf', ()):
        if isinstance(branch, dict) and isinstance(branch.get('properties'), dict):
            return branch
    return None


def _constrain_chunk_schema(
    node: dict,
    *,
    finite: bool,
    nested_key: str | None = None,
    outer_description: str | None = None,
) -> None:
    """Clarify ActionChunk timeline/placement rules and structurally enforce repeat=false on finite chunks."""
    if outer_description is not None:
        node['description'] = outer_description
    obj = _object_branch(node)
    if obj is None:
        return
    if nested_key is not None:
        child = obj['properties'].get(nested_key)
        if isinstance(child, dict):
            _constrain_chunk_schema(child, finite=finite)
        return
    props = obj['properties']
    if finite:
        obj['description'] = (
            'Finite timed input sequence (repeat MUST be false; repeat_from_ms MUST be 0 or omitted). '
            'Steps for the same control or opposing movement directions MUST NOT overlap in [at_ms, at_ms + duration_ms).'
        )
        if 'repeat' in props:
            props['repeat'] = {
                'type': 'boolean', 'enum': [False], 'default': False,
                'description': 'Finite chunk: MUST be false or omitted.',
            }
        if 'repeat_from_ms' in props:
            props['repeat_from_ms'] = {
                'type': 'integer', 'enum': [0], 'default': 0,
                'description': 'Finite chunk: MUST be 0 or omitted.',
            }
    else:
        obj['description'] = (
            'Timed input sequence (put preempt_movement inside this object, never directly on drive). '
            'Steps for the same control or opposing movement directions MUST NOT overlap in [at_ms, at_ms + duration_ms); '
            'repeat_from_ms > 0 requires repeat=true and a step starting at repeat_from_ms.'
        )
    steps_items = props.get('steps', {}).get('items')
    if isinstance(steps_items, dict):
        steps_items['description'] = (
            'One press or repeated press train. Use at_ms (never delay_ms). '
            'Specify count > 1 and every_ms (>= duration_ms + 30) together; omit every_ms when count=1.'
        )


def _tighten_guard_schema(node: dict) -> None:
    obj = _object_branch(node)
    if obj is None:
        return
    props = obj['properties']
    if 'earliest_ms' in props:
        props['earliest_ms']['description'] = (
            'Largest lead before predicted contact in ms (MUST satisfy earliest_ms >= latest_ms, e.g. 240 >= 80).'
        )
    if 'latest_ms' in props:
        props['latest_ms']['description'] = (
            'Smallest lead before predicted contact in ms (MUST satisfy latest_ms <= earliest_ms, e.g. 80 <= 240).'
        )


def _restrict_controls(node, allowed):
    if isinstance(node, dict):
        fields = node.get('properties', {})
        for key in ('control', 'fallback_control'):
            if key in fields:
                node_k = fields[key]
                if 'anyOf' in node_k:
                    for branch in node_k['anyOf']:
                        if isinstance(branch, dict) and branch.get('type') == 'string':
                            branch['enum'] = allowed
                elif node_k.get('type') == 'string':
                    node_k['enum'] = allowed
        for key in ('companion', 'fallback_companion'):
            if key in fields:
                comp = fields[key]
                if 'anyOf' in comp:
                    for branch in comp['anyOf']:
                        if isinstance(branch, dict) and branch.get('type') == 'string':
                            branch['enum'] = allowed
                elif comp.get('type') == 'string':
                    comp['enum'] = allowed
        if 'avoid' in fields:
            avoid = fields['avoid']
            items = avoid.get('items') if isinstance(avoid, dict) else None
            if isinstance(items, dict) and items.get('type') == 'string' and isinstance(items.get('enum'), list):
                items['enum'] = allowed
        for child in node.values():
            _restrict_controls(child, allowed)
    elif isinstance(node, list):
        for child in node:
            _restrict_controls(child, allowed)


def live_tool(controls, records=0, saved_cues=False, *, learning=False, trials=(), lesson=0, advice=False,
              meter=False, reusable_intercept=False, signals=(), counter_ids=(), in_combat=True):
    tool = deepcopy(_live_tool_schema(tuple(controls), records, saved_cues, learning, tuple(trials), lesson))
    props = tool['parameters']['properties']
    if not meter:
        props.pop('on_loss', None)
    if not reusable_intercept or 'intercept' not in props:
        props.pop('reuse_intercept', None)
    if not in_combat:
        # Pure non-combat traversal keeps recall/on_gauge/cues/arm_now/on_loss/intercept/guard ready
        # for immediate arena entry, while trimming heavy mid-combat schemas (move_counters/on_no_depletion).
        props.pop('move_counters', None)
        props['drive']['properties'].pop('on_no_depletion', None)
    if signals and learning and 'arm_now' in props:
        select = props['arm_now']
        select.update(uniqueItems=True, maxItems=min(len(signals), 8))
        select['items']['enum'] = list(signals)
    else:
        props.pop('arm_now', None)
    if counter_ids and learning and 'adopt_counters' in props:
        adopt = props['adopt_counters']
        adopt.update(uniqueItems=True, maxItems=min(len(counter_ids), 8))
        adopt['items']['enum'] = list(counter_ids)
    else:
        props.pop('adopt_counters', None)
    if learning and advice:
        tool['parameters']['required'].append('used_advice')
    else:
        props.pop('used_advice', None)
    props['drive']['description'] = _drive_placement_description(props, props['drive']['properties'])
    return tool


@lru_cache(maxsize=16)
def _live_tool_schema(controls: tuple[str, ...], records: int, saved_cues: bool, learning: bool,
                      trials: tuple[int, ...], lesson: int):
    from .live import Decision

    schema = inline_schema(Decision)
    drive = inline_schema(Drive)
    props = drive['properties']
    keys = [key for key in props['keys']['items']['enum'] if key in controls]
    if keys:
        props['keys']['items']['enum'] = keys
    else:
        props['keys'] = dict(type='array', maxItems=0, items=dict(type='string'))
        props.pop('keys_ms')
        props.pop('travel')
        props.pop('on_stillness')
        props.pop('stillness_yaw', None)
        props.pop('stillness_resume', None)
    buttons = [k for k in controls if k.startswith('mouse_')]
    if buttons:
        props['button'] = dict(type='string', enum=buttons)
    else:
        for key in ('button', 'hold_ms', 'interval_ms'):
            del props[key]
    if 'move_relative' not in controls:
        props['view'] = dict(type='string', enum=['pan'])
        for key in ('target', 'yaw', 'aim_x', 'turn_deg', 'pan_ms', 'pitch', 'pitch_enabled', 'turns', 'stillness_yaw'):
            props.pop(key, None)
        if 'stillness_resume' in props:
            props['stillness_resume']['description'] = (
                'With travel=true and on_stillness, resume travel keys once after the brief detour completes.'
            )
        if 'observe_motion' in props:
            props['observe_motion']['description'] = 'Sample a one-shot action during timed movement.'
    chunk_allowed = [c for c in controls if c != 'move_relative']
    fields = schema['properties']
    if not keys or 'move_relative' not in controls:
        fields.pop('alternate_exits')
    menu_keys = [key for key in controls if key in LIVE_ALL_KEYS]
    if menu_keys:
        fields['menu_control'] = dict(type='string', enum=menu_keys,
                                      description=fields['menu_control']['description'])
    else:
        fields.pop('menu_control')
    if not learning:
        fields['kind']['enum'].remove('debrief')
        fields.pop('checkpoint')
        fields.pop('used_advice')
        fields.pop('study_controls')
        fields.pop('defer_guard')
        fields.pop('defer_prompt')
    if not (learning and lesson):
        fields.pop('lesson')
    else:
        fields['lesson'] = dict(type='integer', enum=[lesson], description='If applying the previous plan, cite its ID.')
    for name in ('trial', 'if_obstructed', 'on_loss', 'intercept', 'guard', 'move_counters'):
        if not (learning and chunk_allowed) or (name == 'trial' and not trials):
            fields.pop(name, None)
        else:
            _restrict_controls(fields[name], chunk_allowed)
    if not (learning and chunk_allowed):
        for name in ('defer_guard', 'defer_prompt', 'arm_now', 'adopt_counters'):
            fields.pop(name, None)
    if 'trial' in fields:
        trial_desc = fields['trial'].get('description')
        fields['trial'] = inline_schema(Trial)
        if trial_desc:
            fields['trial']['description'] = trial_desc
        fields['trial']['properties']['rule']['enum'] = list(trials)
        _restrict_controls(fields['trial'], chunk_allowed)
        _constrain_chunk_schema(fields['trial'], finite=True, nested_key='response')
    if keys:
        _restrict_controls(props['on_stillness'], chunk_allowed)
        _constrain_chunk_schema(
            props['on_stillness'],
            finite=True,
            outer_description=(
                'ONLY set when drive.travel=true AND drive.keys has movement keys (omit when travel=false or keys=[]). '
                'Finite detour (repeat=false); steps for the same control or opposing movement directions MUST NOT '
                'overlap in [at_ms, at_ms + duration_ms). Place stillness_yaw/stillness_resume directly on drive, '
                'NOT inside on_stillness. Choose a brief, visibly safe alternate approach. '
                'After consecutive stops in pan view an identical unsteered hold of blocked keys is skipped. '
                'Omit if no safe detour is visible.'
            ),
        )
        props['travel']['description'] = (
            'ONLY set travel=true when drive.keys includes movement keys (never with keys=[]). '
            'Review in motion, carry across inference, release on standstill; omit keys_ms unless stopping.'
        )
    if not (saved_cues and chunk_allowed):
        schema['properties'].pop('reuse_cues')
    if not chunk_allowed:
        schema['properties'].pop('reserve_cues')
        schema['properties'].pop('reuse_icons')
        schema['properties'].pop('keep_trigger')
        props.pop('chunk_wait_ms')
        props.pop('chunk_requires_unchanged')
        props.pop('chunk_prompt', None)
        fields.pop('independent_chunk')
    else:
        props['chunk_wait_ms']['description'] = (
            'ONLY set when drive.chunk is provided (omit/null when drive.chunk is absent). '
            'Discard this unstarted chunk if input stays occupied past this delay; 0 requires immediate availability.'
        )
        props['chunk_requires_unchanged']['description'] = (
            'ONLY set true when drive.chunk is a finite one-shot sequence (repeat=false) that depends on '
            'the observed scene state remaining unchanged (omit/false when drive.chunk is absent, repeating, '
            'or for movement, defense, or recovery). Skips only this unstarted chunk if a confirmed meter '
            'drop or status change occurs after capture before its first press, keeping keys, camera, and '
            'local reactions active.'
        )
        prompt_allowed = [c for c in chunk_allowed if len(c) == 1 and c.upper() in LETTERS]
        if prompt_allowed and 'chunk_prompt' in props:
            _restrict_controls(props['chunk_prompt'], prompt_allowed)
            props['chunk_prompt']['description'] = (
                'ONLY set when drive.chunk is a finite one-shot sequence (repeat=false) that depends on '
                'a currently visible framed single-key prompt (control must appear in drive.chunk). '
                'Fresh perception verifies the prompt is still present before the chunk starts and skips '
                'only this unstarted chunk (requesting re-observation) if it disappears or changes, '
                'keeping keys, camera, and local reactions active. Omit for promptless probes, movement, '
                'or actions without a visible key prompt.'
            )
        else:
            props.pop('chunk_prompt', None)
    for name in ('chunk', 'watch', 'icon_watch', 'cues', 'on_gauge', 'on_no_depletion'):
        if chunk_allowed:
            _restrict_controls(props[name], chunk_allowed)
        else:
            del props[name]
    if chunk_allowed:
        _constrain_chunk_schema(props['chunk'], finite=False)
        _constrain_chunk_schema(props['on_gauge'], finite=False, nested_key='action')
        _constrain_chunk_schema(props['on_no_depletion'], finite=False, nested_key='action')
        props['cues']['description'] = (
            'JSON array of ColorCue objects in priority order (MUST be an array, e.g. [] or [{...}]). '
            'Use exact ColorCue keys only (min_saturation, min_value, control — never saturation or companion).'
        )
    if 'on_loss' in fields:
        _constrain_chunk_schema(fields['on_loss'], finite=True)
    if 'if_obstructed' in fields:
        _constrain_chunk_schema(fields['if_obstructed'], finite=True)
    if 'intercept' in fields:
        _constrain_chunk_schema(fields['intercept'], finite=True, nested_key='response')
        _constrain_chunk_schema(fields['intercept'], finite=True, nested_key='after_clear')
    if 'guard' in fields:
        _tighten_guard_schema(fields['guard'])
    if records and chunk_allowed:
        recall_desc = schema['properties']['recall'].get('description')
        choice = inline_schema(Recall)
        if recall_desc:
            choice['description'] = recall_desc
        choice['properties']['slot']['maximum'] = records - 1
        _restrict_controls(choice, chunk_allowed)
        _constrain_chunk_schema(choice, finite=False, nested_key='action')
        if 'on_no_depletion' in choice.get('properties', {}):
            _constrain_chunk_schema(choice['properties']['on_no_depletion'], finite=False, nested_key='action')
        schema['properties']['recall'] = choice
    else:
        schema['properties'].pop('recall')
        schema['properties']['kind']['enum'].remove('recall')
    drive['description'] = _drive_placement_description(fields, props)
    schema['properties']['drive'] = drive
    return dict(type='function', name='live_game', strict=False, parameters=schema,
                description='Update ongoing game controls from this viewport, or end the session.')
