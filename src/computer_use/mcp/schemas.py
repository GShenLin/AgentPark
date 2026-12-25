"""Compact (<800 token) MCP tool schemas for Computer Use desktop and 60Hz/125Hz live sessions."""
from __future__ import annotations

from typing import Any


def build_tool_definitions() -> list[dict[str, Any]]:
    """Return 6 concise tool schemas optimized for minimal idle context footprint."""
    return [
        {
            'name': 'cu_windows',
            'description': 'List visible windows.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'filter': {'type': 'string', 'description': 'Case-insensitive title/app filter.'},
                },
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_state',
            'description': 'Capture window inline JPEG + optional UIA elements.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'window_hint': {'type': 'string'},
                    'include_elements': {'type': 'boolean'},
                    'image_profile': {'type': 'string', 'enum': ['fast', 'balanced', 'crisp']},
                    'activate': {'type': 'boolean'},
                },
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_act',
            'description': (
                'Run UI steps and optionally return post-action inline JPEG. '
                'Step formats: {action:"click",x,y}, {action:"press_key",key}, {action:"type_text",text}, '
                '{action:"scroll",x,y,scrollY}, {action:"drag",from_x,from_y,to_x,to_y}, {action:"wait",ms}.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'window_hint': {'type': 'string'},
                    'steps': {'type': 'array', 'minItems': 1, 'items': {'type': 'object'}},
                    'activate': {'type': 'boolean'},
                    'return_screenshot': {'type': 'boolean'},
                    'image_profile': {'type': 'string', 'enum': ['fast', 'balanced', 'crisp']},
                },
                'required': ['steps'],
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_live_start',
            'description': 'Start persistent 60Hz/125Hz live game session (optional H.264 MP4 recording); returns session_id.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'window_hint': {'type': 'string'},
                    'controls': {
                        'oneOf': [
                            {'type': 'string', 'enum': ['all', 'keyboard', 'mouse']},
                            {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                        ],
                    },
                    'record_path': {'type': 'string'},
                    'record_fps': {'type': 'integer', 'minimum': 10, 'maximum': 60},
                    'record_width': {'type': 'integer', 'minimum': 640, 'maximum': 1920},
                },
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_live_policy',
            'description': (
                'Hot-apply LivePolicy (<1ms): move/move_ms, camera_dx/dy/ms, opening_actions, actions, repeat/repeat_gap_ms, '
                'reflexes (red/blue/purple/gold/white_flash, bright_spike, bar_below, luma_below, gate_region/gate_bar_below, switch_mode), '
                'modes (SubPolicy with return_when: luma_above|bar_above|never, return_hold_ms, duration_ms, priority).'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'session_id': {'type': 'string', 'minLength': 1},
                    'policy': {'type': 'object'},
                },
                'required': ['session_id', 'policy'],
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_live_control',
            'description': 'status (inline JPEG + InputSummary), stop (release keys & finalize video), or list active live sessions.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'action': {'type': 'string', 'enum': ['status', 'stop', 'list']},
                    'session_id': {'type': 'string'},
                    'include_image': {'type': 'boolean'},
                },
                'required': ['action'],
                'additionalProperties': False,
            },
        },
    ]
