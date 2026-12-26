"""Ultra-thin (<400 token) 3-tool MCP schema for Computer Use Complex Mode."""
from __future__ import annotations

from typing import Any


def build_complex_tool_definitions() -> list[dict[str, Any]]:
    """Return 3 goal-level tools: start (upsert/re-target), status, and stop."""
    return [
        {
            'name': 'cu_complex_start',
            'description': (
                'Start an autonomous Computer Use Complex Mode task (Coach + 60Hz reflexes/SubPolicies + FlightRecorder + FastPilot). '
                'Idempotent/upsert: calling again on the same window with restart=false updates the goal or injects a live tactical '
                'hint and wakes the Coach immediately without losing session state or FlightRecorder history.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'goal': {'type': 'string', 'minLength': 1, 'description': 'Concrete objective to achieve.'},
                    'window_hint': {'type': 'string', 'description': 'Target window title or app substring.'},
                    'hint': {'type': 'string', 'description': 'Optional tactical guidance or mid-run correction.'},
                    'mode': {'type': 'string', 'enum': ['auto', 'game', 'desktop']},
                    'controls': {
                        'oneOf': [
                            {'type': 'string', 'enum': ['all', 'keyboard', 'mouse']},
                            {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                        ],
                    },
                    'record_path': {'type': 'string', 'description': 'Optional H.264 MP4 output path.'},
                    'restart': {'type': 'boolean', 'description': 'Set true to force a fresh restart instead of in-flight update.'},
                    'task_id': {'type': 'string', 'description': 'Optional existing task_id to update.'},
                },
                'required': ['goal'],
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_complex_status',
            'description': (
                'Inspect current Complex Mode task progress, round diagnosis, active 60Hz mode, FlightRecorder events, '
                'and latest inline JPEG screenshot. Set wait_sec (0-25) to wait for the next round/state change.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'include_image': {'type': 'boolean'},
                    'wait_sec': {'type': 'number', 'minimum': 0, 'maximum': 25},
                },
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_complex_stop',
            'description': 'Stop the Complex Mode task, release all held keys/buttons, and finalize any MP4 recording.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                },
                'additionalProperties': False,
            },
        },
    ]
