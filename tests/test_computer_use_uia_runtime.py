import threading

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.windows_uia_runtime import AutomationRuntime


def test_uia_runtime_reuses_one_initialized_thread_and_finalizes_there():
    events = []

    def initialize():
        events.append(('initialize', threading.get_ident()))
        return type('State', (), {'desktop': object()})()

    def finalize(state):
        events.append(('finalize', threading.get_ident(), id(state)))

    runtime = AutomationRuntime(initialize, finalize)
    try:
        first = runtime.call(lambda desktop: (threading.get_ident(), id(desktop)))
        second = runtime.call(lambda desktop: (threading.get_ident(), id(desktop)))
        assert first[0] == second[0] == events[0][1]
        assert first[1] == second[1]
        assert events == [('initialize', first[0])]
    finally:
        runtime.close()

    assert events[1][0] == 'finalize'
    assert events[1][1] == events[0][1]
    assert events[1][2] == first[1]


def test_uia_runtime_marshals_errors_without_worker_tracebacks():
    state = type('State', (), {'desktop': object()})()
    runtime = AutomationRuntime(lambda: state, lambda _state: None)
    try:
        with pytest.raises(ComputerUseError, match='target moved') as captured:
            runtime.call(lambda _desktop: (_ for _ in ()).throw(ComputerUseError('target moved')))
        traceback_names = []
        current = captured.value.__traceback__
        while current is not None:
            traceback_names.append(current.tb_frame.f_code.co_name)
            current = current.tb_next
        assert '_run' not in traceback_names
        assert '_execute' not in traceback_names
        assert captured.value.__context__ is None
    finally:
        runtime.close()


def test_uia_runtime_rejects_calls_after_close():
    runtime = AutomationRuntime(
        lambda: type('State', (), {'desktop': object()})(), lambda _state: None)
    runtime.close()
    with pytest.raises(RuntimeError, match='closed'):
        runtime.call(lambda desktop: desktop)


@pytest.mark.parametrize('make_result', [
    lambda: object(), lambda: {'nested': [object()]}, lambda: {1: 'invalid key'},
])
def test_uia_runtime_rejects_objects_crossing_thread_boundary(make_result):
    runtime = AutomationRuntime(object, lambda _state: None)
    try:
        with pytest.raises(RuntimeError, match='UI Automation TypeError'):
            runtime.call(lambda _state: make_result())
        assert runtime.call(lambda _state: {'ok': [1, True, None, ('text', 1.5)]}) == {
            'ok': [1, True, None, ('text', 1.5)]}
    finally:
        runtime.close()


def test_uia_runtime_reports_startup_and_cleanup_errors():
    def fail():
        raise OSError('COM initialization failed')

    with pytest.raises(RuntimeError, match='COM initialization failed') as captured:
        AutomationRuntime(fail, lambda _state: None)
    assert captured.value.__context__ is None

    def finalize(_state):
        raise OSError('COM cleanup failed')

    runtime = AutomationRuntime(object, finalize)
    with pytest.raises(RuntimeError, match='COM cleanup failed'):
        runtime.close()


def test_uia_runtime_drains_accepted_work_before_close():
    from concurrent.futures import ThreadPoolExecutor
    started, release = threading.Event(), threading.Event()
    finished = []
    runtime = AutomationRuntime(object, lambda _state: finished.append('closed'))

    def operation(_state):
        started.set()
        assert release.wait(5)
        finished.append('operation')
        return 42

    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(runtime.call, operation)
        assert started.wait(5)
        closing = pool.submit(runtime.close)
        release.set()
        assert pending.result(timeout=5) == 42
        closing.result(timeout=5)
    assert finished == ['operation', 'closed']
