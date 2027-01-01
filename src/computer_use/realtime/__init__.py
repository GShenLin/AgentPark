"""Streamlined 125Hz real-time gameplay motor: WGC capture, InputDriver, local reflex.

Pure schema/contract types are imported eagerly; heavy capture/numpy/input runtime
modules are resolved lazily via PEP 562 ``__getattr__`` so non-Windows hosts
(Android, Linux, macOS) can import contracts without installing ``numpy``.
"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .contracts import (
    Box,
    Contract,
    InputSummary,
    LIVE_ALL_CONTROLS,
    LIVE_KEYS,
    LIVE_MOUSE_BUTTONS,
    LIVE_MOVEMENT_KEYS,
    LiveButton,
    LiveControl,
    LiveKey,
    LivePolicy,
    LocalReflex,
    ReflexDevice,
    SubPolicy,
    TimedAction,
    inline_schema,
)

if TYPE_CHECKING:
    from .capture import Frame, Latest, MAX_FRAME_AGE, WgcStream
    from .flight_recorder import FlightKeyframe, FlightRecorder, FlightSample, RoiMetrics, probe_roi
    from .input_driver import InputDriver
    from .local_reflex import LocalReflexWatcher, ReflexHit
    from .session import CapturedView, LiveGameSession, encode_frame_jpeg

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    'Frame': ('.capture', 'Frame'),
    'Latest': ('.capture', 'Latest'),
    'MAX_FRAME_AGE': ('.capture', 'MAX_FRAME_AGE'),
    'WgcStream': ('.capture', 'WgcStream'),
    'FlightKeyframe': ('.flight_recorder', 'FlightKeyframe'),
    'FlightRecorder': ('.flight_recorder', 'FlightRecorder'),
    'FlightSample': ('.flight_recorder', 'FlightSample'),
    'RoiMetrics': ('.flight_recorder', 'RoiMetrics'),
    'probe_roi': ('.flight_recorder', 'probe_roi'),
    'InputDriver': ('.input_driver', 'InputDriver'),
    'LocalReflexWatcher': ('.local_reflex', 'LocalReflexWatcher'),
    'ReflexHit': ('.local_reflex', 'ReflexHit'),
    'CapturedView': ('.session', 'CapturedView'),
    'LiveGameSession': ('.session', 'LiveGameSession'),
    'encode_frame_jpeg': ('.session', 'encode_frame_jpeg'),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    'Box',
    'CapturedView',
    'Contract',
    'FlightKeyframe',
    'FlightRecorder',
    'FlightSample',
    'Frame',
    'InputDriver',
    'InputSummary',
    'LIVE_ALL_CONTROLS',
    'LIVE_KEYS',
    'LIVE_MOUSE_BUTTONS',
    'LIVE_MOVEMENT_KEYS',
    'Latest',
    'LiveButton',
    'LiveControl',
    'LiveGameSession',
    'LiveKey',
    'LivePolicy',
    'LocalReflex',
    'LocalReflexWatcher',
    'MAX_FRAME_AGE',
    'ReflexDevice',
    'ReflexHit',
    'RoiMetrics',
    'SubPolicy',
    'TimedAction',
    'WgcStream',
    'encode_frame_jpeg',
    'inline_schema',
    'probe_roi',
]
