"""Streamlined 125Hz real-time gameplay motor: WGC capture, InputDriver, local reflex."""
from .capture import Frame, Latest, MAX_FRAME_AGE, WgcStream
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
from .input_driver import InputDriver
from .local_reflex import LocalReflexWatcher, ReflexHit
from .session import CapturedView, LiveGameSession, encode_frame_jpeg

__all__ = [
    'Box',
    'CapturedView',
    'Contract',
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
    'SubPolicy',
    'TimedAction',
    'WgcStream',
    'encode_frame_jpeg',
    'inline_schema',
]
