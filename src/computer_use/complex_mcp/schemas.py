"""Ultra-thin (<400 token) 3-tool MCP schema for Computer Use Complex Mode."""
from __future__ import annotations

from typing import Any


def build_complex_tool_definitions() -> list[dict[str, Any]]:
    """Return 3 goal-level tools: start (upsert/re-target), status, and stop."""
    return [
        {
            'name': 'cu_complex_start',
            'description': (
                'Start/update/resume an autonomous Complex Mode task (Coach + 60Hz reflexes/SubPolicies + FlightRecorder). '
                'With restart=false, updates running tasks in-flight or resumes stopped tasks preserving memory.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'goal': {'type': 'string', 'minLength': 1, 'description': 'Concrete objective.'},
                    'window_hint': {'type': 'string', 'description': 'Window title or app substring.'},
                    'hint': {'type': 'string', 'description': 'One-shot tactical steering for next round.'},
                    'playbook': {'type': 'string', 'description': 'Persistent rules kept across all rounds.'},
                    'profile': {'type': 'object', 'description': 'Persistent window profile (controls_map, hud_rois, notes).'},
                    'mode': {'type': 'string', 'enum': ['auto', 'game', 'desktop']},
                    'controls': {
                        'oneOf': [
                            {'type': 'string', 'enum': ['all', 'keyboard', 'mouse']},
                            {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                        ],
                    },
                    'record_path': {'type': 'string', 'description': 'Optional MP4 output path.'},
                    'restart': {'type': 'boolean', 'description': 'Force fresh restart instead of update/resume.'},
                    'task_id': {'type': 'string', 'description': 'Optional existing task_id.'},
                },
                'required': ['goal'],
                'additionalProperties': False,
            },
        },
        {
            'name': 'cu_complex_status',
            'description': 'Inspect Complex Mode progress, diagnosis, telemetry, and latest JPEG. wait_sec (0-25) waits for next change.',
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
            'description': 'Stop the Complex Mode task, release all held inputs, and finalize MP4 recording.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                },
                'additionalProperties': False,
            },
        },
    ]
