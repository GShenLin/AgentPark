"""Foreground-only timed input. Never activate, repair focus, or wait for UIA with keys held."""
from __future__ import annotations

import time

from . import windows_input as inputs, windows_state as native, windows_uia as uia
from .contracts import ComputerUseError, ControlBusy, ForegroundLost, Observation, PointerAreaError
from .desktop_surface import is_desktop_target


_LEFT_MODIFIERS = {'shift': inputs.KEYS['shift_l'], 'ctrl': inputs.KEYS['control_l']}
_SCANCODE = 0x0008
_KEYUP = 0x0002


def _vk(key: str) -> int:
    if key == 'mouse_left':
        return 1
    if key == 'mouse_right':
        return 2
    if key == 'mouse_middle':
        return 4
    return ord(key.upper()) if len(key) == 1 else inputs.KEYS[key]


class WindowsTimedInput:
    def __init__(self, backend, window: dict, observation: Observation, keys: set[str], *, reflex=False):
        import win32api
        self.backend = backend
        self.window = window
        self.observation = observation
        self.hwnd = window['id']
        self._desktop = is_desktop_target(window)
        self._reflex = reflex
        self.held_buttons = {}
        self._agent_ctrl = False
        self._verified_button = None
        self.pointer_area = None
        if self._desktop:
            if reflex:
                raise ComputerUseError('Realtime reflex requires a single-window target.')
            self.check()
        else:
            if not observation.native_focus or observation.native_focus['foreground_id'] != self.hwnd:
                raise ComputerUseError('Timed input requires a fresh foreground observation.')
            if observation.native_focus['in_menu_mode'] or observation.native_focus['menu_owner_id']:
                raise ComputerUseError('Cannot dispatch timed input to a menu.')
            self.check()
            uia.verify_focus(observation)
            if reflex or any(k.startswith('mouse_') for k in keys):
                root_id = uia._get_runtime().call(lambda client: client.runtime_id(client.window(self.hwnd)))
                if not root_id or root_id != observation.focus:
                    raise ComputerUseError('Realtime input requires focus on the verified window surface.')
                self.verified_root = tuple(root_id)
        if reflex:
            # Continuous sampling owns no physical keys. Check contention at each down edge instead.
            return
        for vk in {0x11, 0x12, 0x5B, 0x5C, *map(_vk, keys)}:
            if win32api.GetAsyncKeyState(vk) & 0x8000:
                raise ComputerUseError('Requested key already down or Ctrl/Alt/Win shortcut active; no input sent.')

    def check(self) -> None:
        self.backend._desktop_available()
        if self._desktop:
            if self.backend.rectangle(self.window) != self.observation.rect:
                raise ComputerUseError('Desktop resolution changed; observe again.')
            for area in self.held_buttons.values():
                self._check_pointer(area)
            return
        import win32gui
        foreground = win32gui.GetForegroundWindow()
        if foreground == 0:
            # Windows briefly reports HWND 0 during window/UI focus transitions; tolerate <=80ms before aborting.
            deadline = time.perf_counter() + 0.080
            while foreground == 0 and time.perf_counter() < deadline:
                time.sleep(0.010)
                foreground = win32gui.GetForegroundWindow()
        if foreground != self.hwnd:
            raise ForegroundLost(f'Foreground changed from {self.hwnd} to {foreground}; input stopped.')
        if (not win32gui.IsWindowEnabled(self.hwnd)
                or not win32gui.IsWindowVisible(self.hwnd) or win32gui.IsIconic(self.hwnd)
                or self.backend.rectangle(self.window) != self.observation.rect):
            raise ComputerUseError('Timed input lost its foreground window or bounds.')
        import win32process
        thread_id, pid = win32process.GetWindowThreadProcessId(self.hwnd)
        if thread_id != self.window['thread_id'] or pid != self.window['pid']:
            raise ComputerUseError('Target window identity changed.')
        native.verify_keyboard(self.hwnd, self.observation.native_focus)
        for area in self.held_buttons.values():
            self._check_pointer(area)

    def key(self, key: str, down: bool) -> None:
        import win32api
        vk = _vk(key)
        if down:
            if win32api.GetAsyncKeyState(vk) & 0x8000:
                raise ControlBusy('Requested key already held.')
            # A player may press a modifier after preflight, between two movement edges.
            modifiers = (0x12, 0x5B, 0x5C) if self._agent_ctrl else (0x11, 0x12, 0x5B, 0x5C)
            if any(win32api.GetAsyncKeyState(mod) & 0x8000 for mod in modifiers):
                raise ControlBusy('Shared shortcut modifier became active.')
        # Check contention on both sides above, but send a concrete physical side
        # to surfaces that distinguish left/right modifiers by scan code.
        flags = 0 if down else _KEYUP
        if self._reflex and key in _LEFT_MODIFIERS:
            scan = win32api.MapVirtualKey(_LEFT_MODIFIERS[key], 0)
            if not scan:
                raise ComputerUseError(f'No keyboard scan code for the left {key} key.')
            inputs.key_event(scan=scan, flags=flags | _SCANCODE)
        else:
            inputs.key_event(vk=vk, flags=flags)
        if key == 'ctrl':
            self._agent_ctrl = down

    def limit_pointer(self, area):
        area.check(self.observation.image_width, self.observation.image_height)
        self.pointer_area = area

    def _owns_point(self, win32gui, point) -> bool:
        if self._desktop:
            left, top, right, bottom = self.observation.rect
            return left <= point[0] < right and top <= point[1] < bottom
        hit = win32gui.WindowFromPoint(point)
        if hit == self.hwnd:
            return True
        get_ancestor = getattr(win32gui, 'GetAncestor', None)
        return bool(hit and get_ancestor and get_ancestor(hit, 2) == self.hwnd)

    def _physical_bounds(self, area) -> tuple[int, int, int, int]:
        left, top, right, bottom = self.observation.rect
        if area is None:
            return left, top, right, bottom
        span_x = right - left
        span_y = bottom - top
        p_left = left + area.x * span_x // self.observation.image_width
        p_top = top + area.y * span_y // self.observation.image_height
        p_right = left + (area.x + area.width) * span_x // self.observation.image_width
        p_bottom = top + (area.y + area.height) * span_y // self.observation.image_height
        return max(left, p_left), max(top, p_top), min(right, p_right), min(bottom, p_bottom)

    def _check_pointer(self, area, point=None):
        import win32gui
        point = point if point is not None else win32gui.GetCursorPos()
        left, top, right, bottom = self.observation.rect
        x = (point[0]-left) * self.observation.image_width // (right-left)
        y = (point[1]-top) * self.observation.image_height // (bottom-top)
        if not self._owns_point(win32gui, point):
            raise PointerAreaError('Pointer is outside the target surface or obscured. Recheck foreground and overlays.')
        if not area.contains(x, y):
            raise PointerAreaError(f'Pointer ({x},{y}) outside authorized area in '
                                   f'{self.observation.image_width}x{self.observation.image_height} image pixels. '
                                   'Check pointer_image and the verified gameplay viewport, not the target box.')

    def _recenter_for_relative(self, win32gui, point: tuple[int, int], dx: int, dy: int) -> tuple[int, int]:
        """Silently recenter inside the verified surface via SetCursorPos (no WM_INPUT delta) before hitting an edge."""
        import win32api
        set_cursor = getattr(win32api, 'SetCursorPos', None)
        if set_cursor is None:
            return point
        b_left, b_top, b_right, b_bottom = self._physical_bounds(self.pointer_area)
        margin_x = min(32, max(0, (b_right - b_left) // 6))
        margin_y = min(32, max(0, (b_bottom - b_top) // 6))
        nx, ny = point[0] + dx, point[1] + dy
        inside_safe = (
            b_left + margin_x <= nx < b_right - margin_x
            and b_top + margin_y <= ny < b_bottom - margin_y
            and self._owns_point(win32gui, (nx, ny))
        )
        if inside_safe:
            return point
        center = ((b_left + b_right) // 2, (b_top + b_bottom) // 2)
        if center == point or not self._owns_point(win32gui, center):
            return point
        if self.pointer_area is not None:
            left, top, right, bottom = self.observation.rect
            cx = (center[0] - left) * self.observation.image_width // (right - left)
            cy = (center[1] - top) * self.observation.image_height // (bottom - top)
            if not self.pointer_area.contains(cx, cy):
                return point
        set_cursor(center)
        return center

    def mouse(self, control, down, area):
        if down and not self.verify_reflex(control, area, 'none'):
            raise ComputerUseError('Mouse button already held or shortcut modifier active.')
        self.reflex_edge(control, down)

    def verify_reflex(self, control, area, player_hold):
        import win32api
        self._verified_button = None
        self.check()
        modifiers = (0x12, 0x5B, 0x5C) if self._agent_ctrl else (0x11, 0x12, 0x5B, 0x5C)
        if any(win32api.GetAsyncKeyState(vk) & 0x8000 for vk in modifiers):
            return False
        if player_hold != 'none':
            if not win32api.GetAsyncKeyState(_vk(player_hold)) & 0x8000:
                return False  # Physical release can outrun the most recent verified UIA sample.
        if win32api.GetAsyncKeyState(_vk(control)) & 0x8000:
            return False
        if control.startswith('mouse_'):
            if area is None:
                raise ComputerUseError('Mouse input requires a verified area.')
            if self.pointer_area is not None:
                import win32gui
                self._recenter_for_relative(win32gui, win32gui.GetCursorPos(), 0, 0)
            self._check_pointer(area)
            self._verified_button = control, area
        return True

    def relinquish_reflex(self, control):
        """Transfer control accounting only. The player's own release ends the physical hold."""
        if control == 'ctrl':
            self._agent_ctrl = False
        self.held_buttons.pop(control, None)

    def reflex_edge(self, control, down):
        if control.startswith('mouse_'):
            verified, self._verified_button = self._verified_button, None
            if down:
                if not verified or verified[0] != control:
                    raise ComputerUseError('Mouse input requires a verified area.')
                self._check_pointer(verified[1])
            inputs.mouse_event(inputs.BUTTONS[control[6:]][0 if down else 1])
            if down:
                self.held_buttons[control] = verified[1]
            else:
                self.held_buttons.pop(control, None)
        else:
            self.key(control, down)

    def relative(self, dx: int, dy: int) -> None:
        import win32gui
        point = win32gui.GetCursorPos()
        if self.pointer_area is not None:
            point = self._recenter_for_relative(win32gui, point, dx, dy)
            self._check_pointer(self.pointer_area, point)
            self._check_pointer(self.pointer_area, (point[0]+dx, point[1]+dy))
        else:
            if not self._owns_point(win32gui, point):
                raise ComputerUseError('Relative input requires the cursor over the target.')
            point = self._recenter_for_relative(win32gui, point, dx, dy)
        if not self._desktop:
            left, top, right, bottom = self.observation.rect
            if not (left <= point[0] + dx < right and top <= point[1] + dy < bottom):
                raise ComputerUseError('Requested relative displacement leaves the window.')
        inputs.move_relative(dx, dy)
