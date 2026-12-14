"""Open a directory in Windows Explorer and show the matching window."""

import os
import time


def open_folder_in_foreground(path: str) -> None:
    import pythoncom
    import pywintypes
    import win32com.client
    import win32con
    import win32gui

    folder = os.path.abspath(path)
    expected = os.path.normcase(os.path.realpath(folder))
    previous = win32gui.GetForegroundWindow()
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        shell.Explore(folder)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            windows = shell.Windows()
            for index in range(windows.Count):
                try:
                    window = windows.Item(index)
                    hwnd = int(window.HWND)
                    if win32gui.GetClassName(hwnd) != "CabinetWClass":
                        continue
                    location = str(window.Document.Folder.Self.Path)
                except (pywintypes.com_error, pywintypes.error, AttributeError):
                    # A ShellWindows entry can disappear or navigate during enumeration.
                    continue
                if os.path.isabs(location) and os.path.normcase(os.path.realpath(location)) == expected:
                    _show_window(hwnd, previous, win32gui, win32con, pywintypes.error)
                    return
            time.sleep(0.05)
    finally:
        pythoncom.CoUninitialize()
    raise OSError(f"Explorer did not report an open window for {folder}")


def _show_window(hwnd, previous, gui, constants, window_error) -> None:
    if gui.IsIconic(hwnd):
        gui.ShowWindow(hwnd, constants.SW_RESTORE)
    if gui.GetForegroundWindow() == hwnd:
        return
    try:
        gui.SetForegroundWindow(hwnd)
    except window_error:
        # Windows may deny keyboard focus to a background backend. Raise the
        # directory in the visual order and preserve Explorer's topmost setting.
        pass
    else:
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            if gui.GetForegroundWindow() == hwnd:
                return
            time.sleep(0.01)

    flags = constants.SWP_NOMOVE | constants.SWP_NOSIZE | constants.SWP_NOACTIVATE | constants.SWP_SHOWWINDOW
    topmost = gui.GetWindowLong(hwnd, constants.GWL_EXSTYLE) & constants.WS_EX_TOPMOST
    gui.SetWindowPos(hwnd, constants.HWND_TOPMOST, 0, 0, 0, 0, flags)
    if not topmost:
        gui.SetWindowPos(hwnd, constants.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    if previous and previous != hwnd:
        ahead = gui.GetWindow(hwnd, constants.GW_HWNDPREV)
        while ahead:
            if ahead == previous:
                raise OSError("Windows did not place Explorer in front of the previous window")
            ahead = gui.GetWindow(ahead, constants.GW_HWNDPREV)
