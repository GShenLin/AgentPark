"""Windows UIA COM binding. All instances and element pointers belong to one MTA.

Import this module on the requesting thread BEFORE starting the UIA worker:
comtypes initializes the importing thread's COM apartment automatically.
No UIA objects are created at import time and no Pythonwin/MFC code is loaded.
"""
from __future__ import annotations

import ctypes
import gc
import threading
from typing import Any, NotRequired, TypedDict

import comtypes
import comtypes.client

from .contracts import ComputerUseError, PatternUnavailable


class ElementRecord(TypedDict):
    index: int
    runtime_id: list[int] | None
    name: str
    control_type: str
    automation_id: str
    rect: list[int]
    enabled: bool
    visible: bool
    password: bool
    value: NotRequired[str]
    value_pattern_supported: NotRequired[bool]


def _set_dpi_context(value: int) -> int:
    function = ctypes.WinDLL('user32', use_last_error=True).SetThreadDpiAwarenessContext
    function.argtypes = [ctypes.c_void_p]
    function.restype = ctypes.c_void_p
    previous = function(ctypes.c_void_p(value))
    if not previous:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(previous)


def _bstr(value: str | None) -> str:
    # COM represents an empty BSTR as either NULL or a zero-length allocation.
    if value is None:
        return ''
    if not isinstance(value, str):
        raise TypeError('UI Automation returned a non-string BSTR.')
    return value


class AutomationClient:
    """Owns COM lifetime, pattern contracts and conversion to plain observations."""

    def __init__(self) -> None:
        self._owner = threading.get_ident()
        self._closed = False
        self._uia = None
        self._condition = None
        self._focus_request = None
        self._surface = self._surface_owner = None
        self._previous_dpi: int | None = None
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        try:
            self._previous_dpi = _set_dpi_context(-4)
            self._types = comtypes.client.GetModule('UIAutomationCore.dll')
            self._uia = comtypes.CoCreateInstance(
                self._types.CUIAutomation._reg_clsid_,
                interface=self._types.IUIAutomation,
                clsctx=comtypes.CLSCTX_INPROC_SERVER,
            )
            self._condition = self._uia.CreateTrueCondition()
            self._control_types = {
                int(getattr(self._types, name)): name[4:-13]
                for name in dir(self._types) if name.startswith('UIA_') and name.endswith('ControlTypeId')
            }
        except BaseException:
            self.close()
            raise

    def _check_thread(self) -> None:
        if threading.get_ident() != self._owner:
            raise RuntimeError('UI Automation objects must stay on their owning thread.')
        if self._closed:
            raise RuntimeError('UI Automation client is closed.')

    def close(self) -> None:
        if self._closed:
            return
        self._check_thread()
        self._surface = self._surface_owner = None
        self._focus_request = None
        self._condition = None
        self._uia = None
        # Release cyclic COM references before the apartment goes away.
        gc.collect()
        try:
            if self._previous_dpi is not None:
                _set_dpi_context(self._previous_dpi)
        finally:
            self._closed = True
            comtypes.CoUninitialize()

    def window(self, hwnd: int) -> Any:
        self._check_thread()
        element = self._uia.ElementFromHandle(hwnd)
        if not element:
            raise ComputerUseError('Window is no longer available; observe again.')
        return element

    def focused(self) -> Any:
        self._check_thread()
        element = self._uia.GetFocusedElement()
        return element if element else None

    def control_surface(self, hwnd, pid, root_id, surface_types, owner=None) -> bool:
        """Keep one MTA element for this input session, refresh its properties on every probe."""
        self._check_thread()
        if self._focus_request is None:
            request = self._uia.CreateCacheRequest()
            # We only read the batched values. Do not create a live provider
            # proxy or walk child elements on the realtime sampling path.
            request.TreeScope = self._types.TreeScope_Element
            request.AutomationElementMode = self._types.AutomationElementMode_None
            names = ('IsPassword', 'HasKeyboardFocus', 'IsEnabled', 'ProcessId', 'NativeWindowHandle',
                     'ControlType', 'RuntimeId', 'IsTextPatternAvailable', 'IsValuePatternAvailable',
                     'IsTextEditPatternAvailable')
            self._focus_properties = [getattr(self._types, f'UIA_{name}PropertyId') for name in names]
            for prop in self._focus_properties:
                request.AddProperty(prop)
            self._focus_request = request
        # Resolving the focused element can cost several application frames.
        # Only an exact, already verified root may use BuildUpdatedCache. On
        # failure drop the proxy and require a new full focus lookup.
        element = self._surface if owner is not None and owner is self._surface_owner else None
        self._surface = self._surface_owner = None
        if element is None:
            element = self.focused()
        if element is None:
            return False
        focus = element.BuildUpdatedCache(self._focus_request)
        if not focus:
            return False
        password, focused, enabled, process, handle, kind, identity, *patterns = (
            focus.GetCachedPropertyValue(prop) for prop in self._focus_properties)
        safe = (password is False and focused is True and enabled is True and process == pid
                and handle == hwnd and kind in surface_types and identity == root_id
                and all(value is False for value in patterns))
        if safe and owner is not None:
            self._surface, self._surface_owner = element, owner
        return safe

    def children(self, element: Any) -> list[Any]:
        self._check_thread()
        children = element.FindAll(self._types.TreeScope_Children, self._condition)
        return [children.GetElement(i) for i in range(children.Length)]

    def runtime_id(self, element: Any) -> list[int] | None:
        self._check_thread()
        value = element.GetRuntimeId()
        return list(value) if value is not None and len(value) else None

    def record(self, element: Any, index: int) -> ElementRecord:
        self._check_thread()
        password = bool(element.CurrentIsPassword)
        rectangle = element.CurrentBoundingRectangle
        control_id = int(element.CurrentControlType)
        return {
            'index': index, 'runtime_id': self.runtime_id(element),
            'name': '[password]' if password else _bstr(element.CurrentName)[:240],
            'control_type': self._control_types.get(control_id, f'ControlType({control_id})'),
            'automation_id': _bstr(element.CurrentAutomationId)[:120],
            'rect': [rectangle.left, rectangle.top, rectangle.right, rectangle.bottom],
            'enabled': bool(element.CurrentIsEnabled), 'visible': not bool(element.CurrentIsOffscreen),
            'password': password,
        }

    def pattern(self, element: Any, name: str) -> Any:
        self._check_thread()
        pattern_id = getattr(self._types, f'UIA_{name}PatternId')
        interface = getattr(self._types, f'IUIAutomation{name}Pattern')
        try:
            unknown = element.GetCurrentPattern(pattern_id)
        except comtypes.COMError as exc:
            if exc.hresult & 0xffffffff == 0x80040204:  # UIA_E_NOTSUPPORTED only
                raise PatternUnavailable(f'Control does not support {name}.') from None
            raise
        if not unknown:
            raise PatternUnavailable(f'Control does not support {name}.')
        # A broken QueryInterface contract is a real failure, not "unsupported".
        return unknown.QueryInterface(interface)

    def value(self, element: Any, limit: int) -> str:
        self._check_thread()
        if element.CurrentIsPassword:
            raise ComputerUseError('Password controls are not exposed by desktop tools.')
        return _bstr(self.pattern(element, 'Value').CurrentValue)[:limit]

    def text(self, element: Any) -> dict[str, str]:
        self._check_thread()
        if element.CurrentIsPassword:
            raise ComputerUseError('Password controls are not exposed by desktop tools.')
        pattern = self.pattern(element, 'Text')
        selection = pattern.GetSelection()
        return {
            'document_text': _bstr(pattern.DocumentRange.GetText(4000)),
            'selected_text': '\n'.join(_bstr(selection.GetElement(i).GetText(1000))
                                       for i in range(min(selection.Length, 4))),
        }

    def set_value(self, element: Any, value: str) -> None:
        self._check_thread()
        if element.CurrentIsPassword:
            raise ComputerUseError('Password controls are not exposed by desktop tools.')
        pattern = self.pattern(element, 'Value')
        pattern.SetValue(value)
        if _bstr(pattern.CurrentValue) != value:
            raise ComputerUseError('Control did not retain the requested value.')

    def perform(self, element: Any, action: str) -> None:
        operations = {
            'invoke': ('Invoke', 'Invoke'), 'expand': ('ExpandCollapse', 'Expand'),
            'collapse': ('ExpandCollapse', 'Collapse'), 'select': ('SelectionItem', 'Select'),
            'toggle': ('Toggle', 'Toggle'),
        }
        if action not in operations:
            raise ComputerUseError('Unsupported secondary action')
        name, method = operations[action]
        getattr(self.pattern(element, name), method)()
