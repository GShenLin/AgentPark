"""Zero-real-input verification for native SendInput GIL release and ReflexEngine stall diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use import input_send_telemetry as telemetry
from src.computer_use import windows_input
from src.computer_use.contracts import ComputerUseError
from src.computer_use.human_guard import HumanInterruptToken, HumanOverrideDetector
from src.computer_use.realtime import engine as engine_mod
from src.computer_use.realtime import engine_diagnostics as engine_diag_mod
from src.computer_use.realtime.capture import Frame, Latest
from src.computer_use.realtime.engine import ReflexEngine
from src.computer_use.realtime.policy import Match, Tuning


REPO_ROOT = Path(__file__).resolve().parents[1]
WIN32_INPUT_RS = REPO_ROOT / 'native' / 'agentpark_native' / 'src' / 'win32_input.rs'
CANDIDATE_DLL = REPO_ROOT / 'native' / 'agentpark_native' / 'target' / 'release' / '_agentpark_native.dll'
WINDOW = dict(app='test', process_started='now', pid=11, id=17, title='board', is_foreground=True)


def _read_pe_imports(dll_path: Path) -> set[str]:
    """Minimal read-only PE32+ import symbol extractor (no external tools, no DLL execution)."""
    data = dll_path.read_bytes()
    assert data[:2] == b'MZ'
    pe_off = int.from_bytes(data[0x3C:0x40], 'little')
    assert data[pe_off:pe_off + 4] == b'PE\x00\x00'
    num_sec = int.from_bytes(data[pe_off + 6:pe_off + 8], 'little')
    opt_size = int.from_bytes(data[pe_off + 20:pe_off + 22], 'little')
    opt = pe_off + 24
    assert int.from_bytes(data[opt:opt + 2], 'little') == 0x20B
    import_rva = int.from_bytes(data[opt + 120:opt + 124], 'little')
    sections = []
    for idx in range(num_sec):
        off = opt + opt_size + idx * 40
        vsize = int.from_bytes(data[off + 8:off + 12], 'little')
        vaddr = int.from_bytes(data[off + 12:off + 16], 'little')
        raw_size = int.from_bytes(data[off + 16:off + 20], 'little')
        raw_ptr = int.from_bytes(data[off + 20:off + 24], 'little')
        sections.append((vaddr, max(vsize, raw_size), raw_ptr))

    def rva_to_off(rva: int) -> int:
        for vaddr, size, raw_ptr in sections:
            if vaddr <= rva < vaddr + size:
                return raw_ptr + (rva - vaddr)
        raise ValueError(f'Unmapped RVA 0x{rva:x}')

    symbols: set[str] = set()
    desc = rva_to_off(import_rva)
    while True:
        orig_first = int.from_bytes(data[desc:desc + 4], 'little')
        name_rva = int.from_bytes(data[desc + 12:desc + 16], 'little')
        first_thunk = int.from_bytes(data[desc + 16:desc + 20], 'little')
        if orig_first == 0 and name_rva == 0 and first_thunk == 0:
            break
        thunk = rva_to_off(orig_first or first_thunk)
        while True:
            entry = int.from_bytes(data[thunk:thunk + 8], 'little')
            if entry == 0:
                break
            if not (entry & (1 << 63)):
                name_off = rva_to_off(entry & 0xFFFFFFFF) + 2
                symbols.add(data[name_off:data.index(b'\x00', name_off)].decode('ascii', errors='replace'))
            thunk += 8
        desc += 20
    return symbols


def test_win32_input_rs_releases_gil_on_all_four_send_paths():
    src = WIN32_INPUT_RS.read_text(encoding='utf-8')
    assert 'AGENTPARK_INPUT_SIGNATURE: usize = 0x41504355' in src
    assert 'Windows rejected input (check target elevation and desktop access).' in src
    assert 'fn dispatch(py: Python<\'_>, input: INPUT) -> PyResult<()>' in src
    assert 'dispatch_with' not in src
    assert 'send_single_input' not in src
    assert src.count('py.allow_threads(') == 1
    assert src.count('SendInput(') == 1
    for fn_name in ('send_key_event', 'send_mouse_event', 'send_move_relative', 'send_move_cursor'):
        match = re.search(rf'pub fn {fn_name}\s*\(([^)]*)\)\s*->\s*PyResult<\(\)>\s*\{{(.*?)\n    \}}', src, re.S)
        assert match is not None and 'py: Python<' in match.group(1)
        assert 'dispatch(py,' in match.group(2)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows native DLL verification')
def test_candidate_release_dll_loads_in_isolation_and_imports_gil_release_symbols(tmp_path):
    if not CANDIDATE_DLL.is_file():
        pytest.skip(f'Candidate DLL not built yet: {CANDIDATE_DLL}')

    imports = _read_pe_imports(CANDIDATE_DLL)
    assert {'PyEval_SaveThread', 'PyEval_RestoreThread', 'SendInput', 'GetSystemMetrics'} <= imports

    staged_pyd = tmp_path / '_agentpark_native.pyd'
    shutil.copy2(CANDIDATE_DLL, staged_pyd)
    probe = (
        "import importlib.machinery, importlib.util, json, sys, numpy as np\n"
        "loader = importlib.machinery.ExtensionFileLoader('_agentpark_native', sys.argv[1])\n"
        "spec = importlib.util.spec_from_loader('_agentpark_native', loader)\n"
        "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)\n"
        "fns = ['send_key_event', 'send_mouse_event', 'send_move_relative', 'send_move_cursor']\n"
        "present = {n: callable(getattr(mod, n, None)) for n in fns}\n"
        "arity = {}\n"
        "for n in fns:\n"
        "  try: getattr(mod, n)()\n"
        "  except TypeError as exc: arity[n] = str(exc)\n"
        "arr = np.full((16, 16, 3), 120, dtype=np.uint8)\n"
        "luma = mod.downscale_luma(arr, 16, 16, 3, True, 8, 8)\n"
        "print(json.dumps({'present': present, 'arity': list(arity), 'crop': len(mod.crop_resize_bgr(arr,16,16,3,0,0,16,16,8,8)), 'luma': len(luma), 'diff': mod.mean_abs_diff_u8(luma, luma)}))\n"
    )
    proc = subprocess.run([sys.executable, '-c', probe, str(staged_pyd)], capture_output=True, text=True, check=True, timeout=20)
    payload = json.loads(proc.stdout)
    assert payload['present'] == {n: True for n in ('send_key_event', 'send_mouse_event', 'send_move_relative', 'send_move_cursor')}
    assert set(payload['arity']) == set(payload['present'])
    assert payload['crop'] == 192 and payload['luma'] == 64 and payload['diff'] == 0.0


def test_windows_input_preserves_failure_contract_and_records_diagnostics(monkeypatch):
    calls, fail = [], {'name': None}

    def make_stub(name):
        def _stub(*args):
            calls.append((name, args))
            if fail['name'] == name:
                raise RuntimeError('Windows rejected input (check target elevation and desktop access).')
        return _stub

    fake_native = SimpleNamespace(
        send_key_event=make_stub('send_key_event'),
        send_mouse_event=make_stub('send_mouse_event'),
        send_move_relative=make_stub('send_move_relative'),
        send_move_cursor=make_stub('send_move_cursor'),
    )
    monkeypatch.setattr(windows_input, '_native_input', lambda: fake_native)

    recorder = telemetry.InputSendRecorder()
    with telemetry.bind_send_recorder(recorder):
        windows_input.key_event(vk=0x57, scan=0x11, flags=0)
        windows_input.mouse_event(0x0800, -120)
        windows_input.move_relative(14, -6)
        windows_input.move_cursor((640, 360))
        assert calls == [
            ('send_key_event', (0x57, 0x11, 0)),
            ('send_mouse_event', (0x0800, (-120) & 0xFFFFFFFF)),
            ('send_move_relative', (14, -6)),
            ('send_move_cursor', (640, 360)),
        ]

        fail['name'] = 'send_key_event'
        with pytest.raises(ComputerUseError, match='Windows rejected input'):
            windows_input.key_event(vk=0x57, flags=2)

    diag = recorder.snapshot()
    assert diag['count'] == 5 and diag['failed_count'] == 1
    assert diag['last_kind'] == 'key_event' and diag['in_flight_kind'] is None
    assert 'diagnostics_error' not in diag

    # Outside any bound execution, calls pass straight through without touching the old recorder.
    fail['name'] = None
    windows_input.move_relative(1, 2)
    assert recorder.snapshot()['count'] == 5


def test_hook_callback_concurrent_with_input_dispatch_does_not_deadlock():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token)
    hook_req, hook_done, stop_hook = threading.Event(), threading.Event(), threading.Event()
    payload = {}

    def fake_hook_thread():
        while not stop_hook.is_set():
            if hook_req.wait(0.01):
                hook_req.clear()
                detector.on_key_down(payload['vk'], payload['extra'], payload['injected'], time.perf_counter())
                hook_done.set()

    hook_thread = threading.Thread(target=fake_hook_thread, daemon=True)
    hook_thread.start()
    try:
        started = time.perf_counter()
        for _ in range(10):
            payload.update(vk=0x57, extra=windows_input.AGENTPARK_INPUT_SIGNATURE, injected=True)
            hook_done.clear()
            hook_req.set()
            assert hook_done.wait(timeout=0.5)
        assert (time.perf_counter() - started) < 0.5 and not token.is_triggered

        engine = ReflexEngine(1.0, Tuning(), None)
        engine.token = token
        with engine.condition:
            for _ in range(2):
                payload.update(vk=0x1B, extra=0, injected=False)
                hook_done.clear()
                hook_req.set()
                assert hook_done.wait(timeout=0.5)
            engine._wake()
        assert token.is_triggered and token.reason == 'double_escape'
    finally:
        stop_hook.set()
        detector.close()
        hook_thread.join(timeout=1.0)


class _StubStream:
    def __init__(self, *, emit_frames: bool = True):
        self.frames = Latest[Frame]()
        self.total = self.stale_frames = 0
        self.latest = None
        self.max_delay = self.max_delivery_gap = 0.0
        self._emit_frames = emit_frames

    @contextmanager
    def run(self, token):
        stop = threading.Event()

        def produce():
            pixels = np.zeros((16, 16, 4), dtype=np.uint8)
            while not stop.is_set() and not token.is_triggered:
                if self._emit_frames:
                    now = time.perf_counter()
                    self.total += 1
                    self.latest = now
                    self.frames.put(Frame(self.total, now, now, pixels))
                time.sleep(0.01)

        worker = threading.Thread(target=produce, daemon=True)
        worker.start()
        try:
            yield self
        finally:
            stop.set()
            worker.join(timeout=1.0)


class _StubScheduler:
    def __init__(self, *, on_tick=None):
        self._on_tick = on_tick
        self.released = self.finished = False
        self.held = True
        self.stop_reason = self.next_deadline = None

    def tick(self, signal, revision, tuning, expired):
        if self._on_tick is not None:
            self._on_tick(signal, revision, tuning, expired)

    def release(self):
        self.released, self.held = True, False

    def stats(self):
        return {'held': self.held}


class _StubDevice:
    verified_root = (1, 2)

    def check(self):
        return None


def _patch_action_inputs(monkeypatch, *, snapshot_fn=None, clock=None):
    now_fn = time.perf_counter if clock is None else clock

    class _FakeActionInputs:
        def __init__(self, window, monitor, *, verified_root=None):
            self.origin = now_fn()

        @contextmanager
        def recording(self):
            self.origin = now_fn()
            yield self

        def snapshot(self, *, live=False):
            if snapshot_fn is not None:
                return snapshot_fn()
            return now_fn(), {'player_available': True, 'held': {'player': [], 'agent': []}, 'events': []}

        def receipt(self):
            return {'input_events': [], 'input_events_truncated': False, 'controls': {}}

    monkeypatch.setattr(engine_mod, 'ActionInputs', _FakeActionInputs)


def test_watchdog_pinpoints_slow_dispatch_tick_and_releases_controls(monkeypatch):
    _patch_action_inputs(monkeypatch)
    real_perf, offset, fired = time.perf_counter, {'sec': 0.0}, {'n': 0}
    monkeypatch.setattr(engine_mod, 'perf_counter', lambda: real_perf() + offset['sec'])

    def slow_tick(signal, *_args):
        if signal is not None and fired['n'] == 0:
            fired['n'] += 1
            time.sleep(0.06)
            offset['sec'] += 2.1

    scheduler = _StubScheduler(on_tick=slow_tick)
    detector = SimpleNamespace(detect=lambda px: (Match(0.99, 8, 8, 1.0, 0.99), px))
    engine = ReflexEngine(10.0, Tuning(), None)

    with pytest.raises(ComputerUseError) as exc_info:
        engine.execute(WINDOW, None, _StubDevice(), _StubStream(emit_frames=True), detector, None, lambda _i, _o: scheduler)

    msg = str(exc_info.value)
    assert msg.startswith('No fresh evaluation for two seconds; session stopped.')
    assert 'dispatch(' in msg and 'slow=1' in msg and 'send(' in msg
    assert scheduler.released is True
    assert engine.diagnostics()['dispatch']['max_tick_ms'] >= 50.0


def test_watchdog_pinpoints_in_flight_control_probe_stall(monkeypatch):
    gate, entered = threading.Event(), threading.Event()

    def blocked_snapshot():
        entered.set()
        gate.wait(timeout=2.0)
        return time.perf_counter(), {'player_available': True, 'held': {'player': [], 'agent': []}, 'events': []}

    _patch_action_inputs(monkeypatch, snapshot_fn=blocked_snapshot)
    real_perf, offset = time.perf_counter, {'sec': 0.0}
    monkeypatch.setattr(engine_mod, 'perf_counter', lambda: real_perf() + offset['sec'])

    def advance_when_blocked(*_args):
        if entered.is_set() and offset['sec'] == 0.0:
            offset['sec'] = 2.05

    scheduler = _StubScheduler(on_tick=advance_when_blocked)
    detector = SimpleNamespace(detect=lambda px: (Match(0.99, 8, 8, 1.0, 0.99), px))
    engine = ReflexEngine(10.0, Tuning(), None)
    try:
        with pytest.raises(ComputerUseError) as exc_info:
            engine.execute(WINDOW, None, _StubDevice(), _StubStream(emit_frames=False), detector, None, lambda _i, _o: scheduler)
    finally:
        gate.set()

    msg = str(exc_info.value)
    assert msg.startswith('No fresh evaluation for two seconds; session stopped.')
    assert 'capture(n=0,' in msg and 'controls(n=0,' in msg and 'in_flight_ms=' in msg
    assert scheduler.released is True


def test_watchdog_pinpoints_in_flight_perception_detect_stall(monkeypatch):
    _patch_action_inputs(monkeypatch)
    gate, entered = threading.Event(), threading.Event()

    def blocked_detect(px):
        entered.set()
        gate.wait(timeout=2.0)
        return Match(0.99, 8, 8, 1.0, 0.99), px

    real_perf, offset = time.perf_counter, {'sec': 0.0}
    monkeypatch.setattr(engine_mod, 'perf_counter', lambda: real_perf() + offset['sec'])

    def advance_when_blocked(*_args):
        if entered.is_set() and offset['sec'] == 0.0:
            offset['sec'] = 2.05

    scheduler = _StubScheduler(on_tick=advance_when_blocked)
    engine = ReflexEngine(10.0, Tuning(), None)
    try:
        with pytest.raises(ComputerUseError) as exc_info:
            engine.execute(WINDOW, None, _StubDevice(), _StubStream(emit_frames=True), SimpleNamespace(detect=blocked_detect), None, lambda _i, _o: scheduler)
    finally:
        gate.set()

    msg = str(exc_info.value)
    assert msg.startswith('No fresh evaluation for two seconds; session stopped.')
    assert 'perceive(eval=0,' in msg
    diag = engine.diagnostics()
    assert diag['controls']['probes'] >= 1 and diag['capture']['captured'] >= 1 and diag['perception']['last_frame_seq'] >= 1
    assert scheduler.released is True


def test_watchdog_threshold_not_relaxed_below_two_seconds(monkeypatch):
    origin, clock_now = 100.0, [100.0]

    def clock() -> float:
        return clock_now[0]

    def advance_to(elapsed: float) -> None:
        target = origin + elapsed
        if target < clock_now[0]:
            raise ValueError(f'Clock must be monotonic: {target} < {clock_now[0]}')
        clock_now[0] = target

    _patch_action_inputs(monkeypatch, clock=clock)
    monkeypatch.setattr(engine_mod, 'perf_counter', clock)
    monkeypatch.setattr(engine_diag_mod, 'perf_counter', clock)
    steps, tick_ages = (1.9, 2.0, 2.01), []

    def step_clock(*_args):
        tick_ages.append(clock() - engine.origin)
        if len(tick_ages) <= len(steps):
            advance_to(steps[len(tick_ages) - 1])
        else:
            advance_to(engine.seconds)
            scheduler.stop_reason = 'watchdog_did_not_stop'

    scheduler = _StubScheduler(on_tick=step_clock)
    detector = SimpleNamespace(detect=lambda px: (Match(0.99, 8, 8, 1.0, 0.99), px))
    engine = ReflexEngine(10.0, Tuning(), None)

    with pytest.raises(ComputerUseError, match='No fresh evaluation for two seconds; session stopped.'):
        engine.execute(WINDOW, None, _StubDevice(), _StubStream(emit_frames=False), detector, None, lambda _i, _o: scheduler)

    assert engine.origin == origin and len(tick_ages) == 3
    assert tick_ages[0] == 0.0 and tick_ages[1] == pytest.approx(1.9) and tick_ages[2] == 2.0
    assert clock() - engine.origin == pytest.approx(2.01)
    assert scheduler.released is True and scheduler.held is False and scheduler.stop_reason is None
