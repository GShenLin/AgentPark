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


_LAYOUT_WRAPPER_TYPES = frozenset({"Pane", "Group", "Custom", "Separator", "Thumb", "ScrollBar"})
_PREVIOUS_RUNTIME_IDS: dict[int, set[tuple[int, ...]]] = {}


def fit_accessibility_tree(tree: str, max_chars: int = 4000) -> str:
    """80% head / 20% tail budget split so dialog footer buttons (OK/Save/Cancel) are never clipped."""
    if not tree or len(tree) <= max_chars:
        return tree
    head_budget = int(max_chars * 0.8)
    tail_budget = max(0, max_chars - head_budget - 48)
    lines = tree.splitlines()
    head_lines: list[str] = []
    head_used = 0
    head_idx = 0
    for idx, line in enumerate(lines):
        cost = len(line) + 1
        if head_lines and head_used + cost > head_budget:
            break
        head_lines.append(line)
        head_used += cost
        head_idx = idx + 1
    tail_lines: list[str] = []
    tail_used = 0
    tail_idx = len(lines)
    for idx in range(len(lines) - 1, head_idx - 1, -1):
        line = lines[idx]
        cost = len(line) + 1
        if tail_lines and tail_used + cost > tail_budget:
            break
        tail_lines.append(line)
        tail_used += cost
        tail_idx = idx
    tail_lines.reverse()
    omitted = max(0, tail_idx - head_idx)
    if omitted == 0:
        return "\n".join(head_lines + tail_lines)[:max_chars]
    return "\n".join([*head_lines, f"... ({omitted} controls omitted) ...", *tail_lines])


def _runtime_id_key(rid: object) -> tuple[int, ...] | None:
    if isinstance(rid, (list, tuple)) and rid:
        try:
            return tuple(int(x) for x in rid)
        except Exception:
            return None
    return None


def _is_skippable_layout_wrapper(record: dict, *, depth: int, is_focused: bool) -> bool:
    if depth == 0 or is_focused or record.get("password"):
        return False
    if record.get("control_type") not in _LAYOUT_WRAPPER_TYPES:
        return False
    if str(record.get("name") or "").strip():
        return False
    if "value" in record and str(record.get("value") or "").strip():
        return False
    return True


def _observe(client, hwnd, include_text, limit, cancel):
    from src.tool.tool_tasks import report_tool_progress
    root = client.window(hwnd)
    focus = client.focused()
    focus_id = client.runtime_id(focus) if focus is not None else None
    result = {'focus': focus_id, 'root_id': client.runtime_id(root), 'elements': [], 'accessibility': None}
    if not include_text:
        return result
    prev_ids = _PREVIOUS_RUNTIME_IDS.get(hwnd)
    current_ids: set[tuple[int, ...]] = set()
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
        rid_key = _runtime_id_key(record.get('runtime_id'))
        is_focused = focus_id is not None and record.get('runtime_id') == focus_id
        if not password and text_budget > 0 and record['control_type'] in ('Edit', 'Document'):
            try:
                value = client.value(element, min(2000, text_budget))
                record['value'] = value
                text_budget -= len(value)
            except PatternUnavailable:
                record['value_pattern_supported'] = False
        if not _is_skippable_layout_wrapper(record, depth=depth, is_focused=is_focused):
            text_budget -= len(record['name']) + len(record['automation_id'])
            if rid_key is not None:
                current_ids.add(rid_key)
            is_new = prev_ids is not None and rid_key is not None and rid_key not in prev_ids
            if is_new:
                record['is_new'] = True
            elements.append(record)
            value_text = f" value={record['value']!r}" if 'value' in record else ''
            marker = '*' if is_new else ''
            lines.append(f"{'  ' * depth}{marker}{record['index']} {record['control_type']} {record['name']}{value_text}")
            if text_budget <= 0:
                truncated = True
                break
        if depth < 10:
            pending.extend((child, depth + 1) for child in client.children(element))
        else:
            truncated = True
    if current_ids:
        if len(_PREVIOUS_RUNTIME_IDS) >= 32 and hwnd not in _PREVIOUS_RUNTIME_IDS:
            _PREVIOUS_RUNTIME_IDS.pop(next(iter(_PREVIOUS_RUNTIME_IDS)), None)
        _PREVIOUS_RUNTIME_IDS[hwnd] = current_ids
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
