"""Explicit isolation tests between legacy single-shot replay_kernel.py and Protocol 1 replay_service.py."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from src.computer_use.fast_actor.learning.damage_replay_worker import _WORKER
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.replay_kernel import study as kernel_study
from tests.test_computer_use_damage_replay import samples

_REALTIME_DIR = Path(__file__).resolve().parents[1] / 'src' / 'computer_use' / 'realtime'
_LEGACY_ENTRY = _REALTIME_DIR / 'replay_kernel.py'
_SERVICE_ENTRY = _REALTIME_DIR / 'replay_service.py'


def _sample_event() -> dict:
    frames = list(samples())
    ev = ImpactEvidence(
        key='f' * 32,
        response=ResponseWindow(control='x', companion='v', earliest_ms=220, latest_ms=60, hold_ms=160),
        before=0.9,
        after=0.8,
        reaction_ms=25,
        press_lead_ms=-20,
    )
    return dict(
        frame=48,
        at_ms=1920,
        intervention=ev.model_dump(),
        samples=[
            [s.ms, s.frame, [[sub.number, sub.views.hex()] for sub in s.subjects]]
            for s in frames
            if s.segment == 7 and 1920 - 2300 <= s.ms < 1920
        ],
    )


def test_worker_entrypoint_targets_dedicated_replay_service():
    assert _WORKER.resolve() == _SERVICE_ENTRY.resolve()
    assert _LEGACY_ENTRY.resolve() != _SERVICE_ENTRY.resolve()


def test_legacy_replay_kernel_cli_preserves_single_shot_json_array_contract_and_rejects_protocol_envelope():
    empty = subprocess.run(
        [sys.executable, '-B', '-I', str(_LEGACY_ENTRY)],
        input=b'[]',
        capture_output=True,
        timeout=20,
    )
    assert empty.returncode == 0, empty.stderr
    assert empty.stdout == b'[]'

    event = _sample_event()
    single = subprocess.run(
        [sys.executable, '-B', '-I', str(_LEGACY_ENTRY)],
        input=json.dumps([event]).encode('ascii'),
        capture_output=True,
        timeout=20,
    )
    assert single.returncode == 0, single.stderr
    rows = json.loads(single.stdout.decode('utf-8'))
    assert isinstance(rows, list) and len(rows) == 1
    assert Study.model_validate(rows[0], strict=True).model_dump() == kernel_study(event)

    # Legacy CLI must NOT accept Protocol 1 dict envelopes via guessing or fallback.
    wrong = subprocess.run(
        [sys.executable, '-B', '-I', str(_LEGACY_ENTRY)],
        input=json.dumps({'protocol': 1, 'type': 'study', 'id': 1, 'event': event}).encode('ascii'),
        capture_output=True,
        timeout=20,
    )
    assert wrong.returncode != 0


def test_replay_service_cli_enforces_strict_protocol_1_and_rejects_legacy_array():
    rejected = subprocess.run(
        [sys.executable, '-B', '-I', str(_SERVICE_ENTRY)],
        input=b'[]\n',
        capture_output=True,
        timeout=20,
    )
    assert rejected.returncode == 2
    assert rejected.stdout.strip() == b'{"protocol":1,"type":"ready"}'
    assert b'Invalid replay protocol envelope.' in rejected.stderr

    event = _sample_event()
    wire = (
        json.dumps({'protocol': 1, 'type': 'study', 'id': 7, 'event': event}, separators=(',', ':')) + '\n'
        + json.dumps({'protocol': 1, 'type': 'shutdown'}, separators=(',', ':')) + '\n'
    ).encode('ascii')
    ok = subprocess.run(
        [sys.executable, '-B', '-I', str(_SERVICE_ENTRY)],
        input=wire,
        capture_output=True,
        timeout=20,
    )
    assert ok.returncode == 0, ok.stderr
    lines = [json.loads(line.decode('utf-8')) for line in ok.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0] == {'protocol': 1, 'type': 'ready'}
    assert lines[1]['protocol'] == 1 and lines[1]['type'] == 'result' and lines[1]['id'] == 7 and lines[1]['ok'] is True
    assert Study.model_validate(lines[1]['study'], strict=True).model_dump() == kernel_study(event)
