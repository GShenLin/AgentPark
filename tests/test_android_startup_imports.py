"""Regression tests ensuring Android / non-Windows startup does not require numpy."""
from __future__ import annotations

import subprocess
import sys


def test_web_backend_imports_without_numpy():
    script = """
import sys


class _BlockNumpy:
    def find_spec(self, fullname, path, target=None):
        if fullname == 'numpy' or fullname.startswith('numpy.'):
            raise ModuleNotFoundError("No module named 'numpy'", name='numpy')
        return None


sys.meta_path.insert(0, _BlockNumpy())

import src.android_runtime  # noqa: F401
from src.computer_use.realtime.contracts import Contract, LivePolicy  # noqa: F401
from src.web_backend.facade import WebBackendFacade  # noqa: F401

assert 'numpy' not in sys.modules
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_realtime_package_lazy_exports():
    import src.computer_use.realtime as realtime

    assert "LiveGameSession" in realtime.__all__
    assert "FlightRecorder" in realtime.__all__
    assert realtime.Contract is not None
    assert realtime.LivePolicy is not None
