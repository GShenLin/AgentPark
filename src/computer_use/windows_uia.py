"""UIA observation and guarded actions; native pointers never leave the worker."""
from __future__ import annotations

import atexit
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

from src.runtime_cancellation import raise_if_cancel_requested
from .contracts import ComputerUseError, PatternUnavailable
from .windows_uia_runtime import AutomationRuntime

if TYPE_CHECKING:
    from .windows_uia_native import AutomationClient

_runtime_lock = threading.Lock()
_runtime: AutomationRuntime[AutomationClient] | None = None


def _get_runtime() -> AutomationRuntime[AutomationClient]:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            # Import comtypes on this caller, not on the future MTA worker:
            # its initial import initializes the importing thread as STA.
            from .windows_uia_native import AutomationClient
            _runtime = AutomationRuntime(AutomationClient, lambda client: client.close())
        return _runtime


def _close_runtime() -> None:
    global _runtime
    with _runtime_lock:
        runtime, _runtime = _runtime, None
        if runtime is not None:
            runtime.close()


atexit.register(_close_runtime)


def observe(hwnd, include_text, limit, cancel):
    return _get_runtime().call(
        lambda client: _observe(client, hwnd, include_text, limit, cancel))


def _observe(client, hwnd, include_text, limit, cancel):
    from src.tool.tool_tasks import report_tool_progress
    root = client.window(hwnd)
    focus = client.focused()
    focus_id = client.runtime_id(focus) if focus is not None else None
    result = {'focus': focus_id, 'root_id': client.runtime_id(root), 'elements': [], 'accessibility': None}
    if not include_text:
        return result
    pending = deque([(root, 0)])
    lines = []
    elements = []
    deadline = time.monotonic() + 4
    truncated = False
    text_budget = 12000
    while pending and len(elements) < limit:
        raise_if_cancel_requested(cancel)
        if deadline is not None and time.monotonic() >= deadline:
            report_tool_progress({'state': 'reading_accessibility_tree', 'elements_read': len(elements)}, request_report=True)
            deadline = None
        element, depth = pending.popleft()
        record = client.record(element, len(elements))
        password = record['password']
        text_budget -= len(record['name']) + len(record['automation_id'])
        if not password and text_budget > 0 and record['control_type'] in ('Edit', 'Document'):
            try:
                value = client.value(element, min(2000, text_budget))
                record['value'] = value
                text_budget -= len(value)
            except PatternUnavailable:
                record['value_pattern_supported'] = False
        elements.append(record)
        value_text = f" value={record['value']!r}" if 'value' in record else ''
        lines.append(f"{'  ' * depth}{record['index']} {record['control_type']} {record['name']}{value_text}")
        if text_budget <= 0:
            truncated = True
            break
        if depth < 10:
            pending.extend((child, depth + 1) for child in client.children(element))
        else:
            truncated = True
    result['elements'] = elements
    focus_record = next((e for e in elements if focus_id is not None and e['runtime_id'] == focus_id), None)
    result['accessibility'] = {'tree': '\n'.join(lines), 'elements': elements,
                               'focused_element': focus_record, 'truncated': truncated or bool(pending)}
    if focus_record and not focus_record['password'] and focus is not None:
        try:
            result['accessibility'].update(client.text(focus))
        except PatternUnavailable:
            result['accessibility']['text_pattern_supported'] = False
    return result


def _resolve_element(client, hwnd, record, cancel=None):
    """Resolve by runtime identity, never by a potentially shifted list index."""
    from src.tool.tool_tasks import report_tool_progress
    pending = deque([client.window(hwnd)])
    deadline = time.monotonic() + 4
    count = 0
    while pending and count < 1000:
        raise_if_cancel_requested(cancel)
        if deadline is not None and time.monotonic() >= deadline:
            report_tool_progress({'state': 'resolving_control', 'elements_read': count}, request_report=True)
            deadline = None
        item = pending.popleft()
        count += 1
        if record['runtime_id'] is not None and client.runtime_id(item) == record['runtime_id']:
            current = client.record(item, record['index'])
            if current['password']:
                raise ComputerUseError('Password controls are not exposed by desktop tools.')
            if not current['enabled'] or not current['visible']:
                raise ComputerUseError('Control is no longer visible and enabled; observe again.')
            if current['rect'] != record['rect']:
                raise ComputerUseError('Control moved since observation; observe again.')
            return item
        pending.extend(client.children(item))
    raise ComputerUseError('Control is no longer present; observe again.')


def element_action(hwnd, record, action, args, cancel, guard):
    def operation(client):
        element = _resolve_element(client, hwnd, record, cancel)
        guard()
        if action == 'set_value':
            value = args.get('value')
            if not isinstance(value, str) or len(value) > 4000:
                raise ComputerUseError('value must be text of at most 4000 characters')
            client.set_value(element, value)
            return None
        if action == 'perform_secondary_action':
            client.perform(element, args.get('action'))
            return None
        if action != 'click':
            raise ComputerUseError('element_index is supported by click, set_value and perform_secondary_action')
        box = client.record(element, record['index'])['rect']
        return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2

    return _get_runtime().call(operation)


def verify_focus(observation):
    def operation(client):
        current = client.focused()
        if current is None or observation.focus is None or client.runtime_id(current) != observation.focus:
            raise ComputerUseError('Keyboard focus changed or is unknown; observe again before typing.')
        if current.CurrentIsPassword:
            raise ComputerUseError('Password controls are not exposed by desktop tools.')

    _get_runtime().call(operation)
