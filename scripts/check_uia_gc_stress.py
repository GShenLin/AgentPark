"""Cold-process regression for UIA initialization racing with cyclic GC.

Does not move focus or operate user windows. Every child blocks imports of the
retired backend, uses the real COM adapter, and must exit cleanly within 60 s.
"""
from __future__ import annotations

import argparse
import faulthandler
import gc
import importlib.abc
import json
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class RejectRetiredBackend(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('pywinauto', 'win32ui'):
            raise ImportError(f'Retired UIA dependency requested: {fullname}')


def child(cycles: int) -> dict:
    import ctypes
    ctypes.windll.kernel32.SetErrorMode(0x0002)
    faulthandler.enable()
    sys.meta_path.insert(0, RejectRetiredBackend())
    sys.setswitchinterval(0.000001)
    ready, stop = threading.Event(), threading.Event()
    collections = 0

    def collect():
        nonlocal collections
        ready.set()
        while not stop.is_set():
            gc.collect()
            collections += 1
            # Exercise interleavings without monopolizing the interpreter.
            stop.wait(0.001)

    collector = threading.Thread(target=collect, name='uia-gc-stress')
    collector.start()
    ready.wait()
    try:
        from src.computer_use import windows_uia as uia
        with ThreadPoolExecutor(max_workers=4) as pool:
            for _ in range(cycles):
                # Backend callers are pooled threads; race their first request
                # as well as GC, and verify they share exactly one MTA owner.
                runtimes = list(pool.map(lambda _index: uia._get_runtime(), range(4)))
                runtime = runtimes[0]
                assert all(candidate is runtime for candidate in runtimes)

                def query():
                    return runtime.call(lambda client: client.record(client._uia.GetRootElement(), 0))

                for result in pool.map(lambda _index: query(), range(8)):
                    assert result['runtime_id'] and len(result['rect']) == 4
                uia._close_runtime()
        forbidden = [name for name in sys.modules if name.split('.')[0] in ('win32ui', 'pywinauto')]
        assert not forbidden, forbidden
        get_module = ctypes.WinDLL('kernel32').GetModuleHandleW
        get_module.argtypes = [ctypes.c_wchar_p]
        get_module.restype = ctypes.c_void_p
        assert not get_module('win32ui.pyd'), 'Native win32ui DLL was loaded'
        assert not any(t.name == 'computer-use-uia' for t in threading.enumerate())
        return {'cycles': cycles, 'queries': cycles * 8, 'gc_collections': collections,
                'forbidden_modules': forbidden, 'win32ui_dll_loaded': False}
    finally:
        stop.set()
        collector.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--child', action='store_true')
    parser.add_argument('--runs', type=int, default=10)
    parser.add_argument('--cycles', type=int, default=20)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('This regression requires Windows.')
    if args.runs < 1 or args.cycles < 1:
        parser.error('runs and cycles must be positive')
    if args.child:
        print(json.dumps(child(args.cycles)), flush=True)
        return
    results = []
    for trial in range(args.runs):
        completed = subprocess.run(
            [sys.executable, '-X', 'utf8', '-X', 'faulthandler', __file__, '--child',
             '--cycles', str(args.cycles)], capture_output=True, text=True, encoding='utf-8',
            timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        entry = {'trial': trial + 1, 'exit_code': completed.returncode,
                 'stdout': completed.stdout, 'stderr': completed.stderr}
        results.append(entry)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(results, indent=2), encoding='utf-8')
        if completed.returncode or completed.stderr:
            raise RuntimeError(f'UIA stress process failed: {entry}')
        details = json.loads(completed.stdout)
        print(json.dumps({'trial': trial + 1, **details}), flush=True)
    print(f'PASS: {args.runs} cold processes; {args.runs * args.cycles} MTA lifecycles; '
          f'{args.runs * args.cycles * 8} queries; no retired imports or native DLL.')


if __name__ == '__main__':
    main()
