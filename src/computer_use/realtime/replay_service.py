"""Persistent line-framed Protocol 1 damage replay service. Isolated from legacy replay_kernel CLI."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

_PROTOCOL_VERSION = 1
_WIN_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def _load_study():
    """Load study() from sibling replay_kernel.py without relying on sys.path under python -I."""
    if __package__:
        from .replay_kernel import study
        return study
    kernel_path = Path(__file__).resolve().with_name('replay_kernel.py')
    spec = importlib.util.spec_from_file_location('_agentpark_replay_kernel', kernel_path)
    if spec is None or spec.loader is None:
        raise ImportError(f'Unable to load replay kernel from {kernel_path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.study


def _reject_json_constant(token: str):
    raise ValueError(f'Unsupported JSON constant: {token}')


def _write_message(payload: dict) -> None:
    line = (json.dumps(payload, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()


def _lower_worker_priority() -> None:
    """Lower worker CPU priority after startup imports so compute never crowds live input."""
    if sys.platform != 'win32':
        return
    import ctypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.SetPriorityClass.restype = ctypes.c_int
    if not k32.SetPriorityClass(k32.GetCurrentProcess(), _WIN_BELOW_NORMAL_PRIORITY_CLASS):
        err = ctypes.get_last_error()
        raise OSError(err, f'SetPriorityClass(BELOW_NORMAL_PRIORITY_CLASS) failed with Win32 error {err}')


def serve() -> int:
    """Serve newline-delimited Protocol 1 study requests over binary stdio until shutdown or EOF."""
    study = _load_study()
    _lower_worker_priority()
    try:
        _write_message({'protocol': _PROTOCOL_VERSION, 'type': 'ready'})
    except BrokenPipeError:
        return 0
    stdin = sys.stdin.buffer
    while True:
        raw_line = stdin.readline()
        if not raw_line:
            return 0
        if not raw_line.strip():
            continue
        try:
            msg = json.loads(raw_line.decode('utf-8'), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            sys.stderr.write(f'Invalid replay request JSON: {exc}\n')
            sys.stderr.flush()
            return 2
        if not isinstance(msg, dict) or msg.get('protocol') != _PROTOCOL_VERSION:
            sys.stderr.write('Invalid replay protocol envelope.\n')
            sys.stderr.flush()
            return 2
        msg_type = msg.get('type')
        if msg_type == 'shutdown':
            return 0
        req_id = msg.get('id')
        event = msg.get('event')
        if (msg_type != 'study'
                or not isinstance(req_id, int) or isinstance(req_id, bool)
                or not isinstance(event, dict)):
            sys.stderr.write(f'Invalid replay request message: {msg_type!r}\n')
            sys.stderr.flush()
            return 2
        try:
            result = study(event)
            _write_message({
                'protocol': _PROTOCOL_VERSION,
                'type': 'result',
                'id': req_id,
                'ok': True,
                'study': result,
            })
        except BrokenPipeError:
            return 0
        except Exception as exc:
            try:
                _write_message({
                    'protocol': _PROTOCOL_VERSION,
                    'type': 'result',
                    'id': req_id,
                    'ok': False,
                    'error': f'{type(exc).__name__}: {exc}',
                })
            except BrokenPipeError:
                return 0


if __name__ == '__main__':
    raise SystemExit(serve())
