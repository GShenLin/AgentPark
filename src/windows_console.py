"""Win32 handles and visibility for a real console or its terminal host."""
import ctypes
import sys
from threading import Lock

SW_HIDE = 0
SW_RESTORE = 9
GA_ROOTOWNER = 3
PSEUDO_CONSOLE_WINDOW_CLASS = "PseudoConsoleWindow"
WINDOWS_TERMINAL_WINDOW_CLASS = "CASCADIA_HOSTING_WINDOW_CLASS"

_visibility_lock = Lock()


def _open_console_streams(*, replace: bool) -> None:
    for name, path, mode in (("stdin", "CONIN$", "r"), ("stdout", "CONOUT$", "w"), ("stderr", "CONOUT$", "w")):
        if replace or getattr(sys, name) is None:
            stream = open(path, mode, encoding="utf-8", buffering=1)
            setattr(sys, name, stream)
            setattr(sys, f"__{name}__", stream)


def initialize_server_console() -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not _get_console_window() and not kernel.AllocConsole():
        raise ctypes.WinError(ctypes.get_last_error())
    handle = resolve_console_window()
    show_window(handle, SW_HIDE)
    if not kernel.SetConsoleTitleW("AgentPark"):
        raise ctypes.WinError(ctypes.get_last_error())
    _open_console_streams(replace=True)


def attach_redirected_pipes() -> None:
    # Windowed PyInstaller leaves sys.std* unset even for inherited pipes.
    # CONOUT$ would break JSON-RPC redirection and start a separate console.
    import msvcrt
    import os

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.restype = ctypes.c_void_p
    for name, number, mode in (("stdin", -10, "r"), ("stdout", -11, "w"), ("stderr", -12, "w")):
        if getattr(sys, name) is not None:
            continue
        handle = kernel.GetStdHandle(number)
        if handle in (None, ctypes.c_void_p(-1).value):
            if name != "stderr":
                raise RuntimeError("JSON-RPC requires redirected standard input and output.")
            stream = open(os.devnull, "w", encoding="utf-8")
        else:
            flags = os.O_BINARY | (os.O_RDONLY if mode == "r" else os.O_WRONLY)
            stream = os.fdopen(msvcrt.open_osfhandle(handle, flags), mode, encoding="utf-8", buffering=1)
        setattr(sys, name, stream)
        setattr(sys, "__" + name + "__", stream)


def attach_cli_streams() -> None:
    # Keep redirected handles in pipes/batch jobs. A GUI subsystem image needs
    # to attach explicitly when invoked interactively in an existing terminal.
    if all(stream is not None for stream in (sys.stdin, sys.stdout, sys.stderr)):
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not _get_console_window() and not kernel.AttachConsole(-1) and not kernel.AllocConsole():
        raise ctypes.WinError(ctypes.get_last_error())
    _open_console_streams(replace=False)


def toggle_server_console() -> bool:
    with _visibility_lock:
        handle = resolve_console_window()
        if not handle:
            raise RuntimeError("The AgentPark backend has no attached console")
        show_window(handle, SW_HIDE if is_window_visible(handle) else SW_RESTORE)
        return is_window_visible(handle)


def _get_console_window() -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.restype = ctypes.c_void_p
    return int(kernel32.GetConsoleWindow() or 0)


def resolve_console_window() -> int:
    console_handle = _get_console_window()
    if console_handle <= 0:
        return 0
    if _get_window_class_name(console_handle) != PSEUDO_CONSOLE_WINDOW_CLASS:
        return console_handle

    terminal_handle = _get_ancestor_window(console_handle, GA_ROOTOWNER)
    if terminal_handle <= 0 or _get_window_class_name(terminal_handle) != WINDOWS_TERMINAL_WINDOW_CLASS:
        raise RuntimeError(
            "The console is hosted by a pseudoconsole, but its Windows Terminal window could not be resolved"
        )
    return terminal_handle


def _get_ancestor_window(handle: int, relationship: int) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    user32.GetAncestor.restype = ctypes.c_void_p
    return int(user32.GetAncestor(ctypes.c_void_p(handle), relationship) or 0)


def _get_window_class_name(handle: int) -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    buffer = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(ctypes.c_void_p(handle), buffer, len(buffer))
    if length <= 0:
        error_code = ctypes.get_last_error()
        if error_code:
            raise OSError(error_code, "Unable to read the console window class")
        return ""
    return buffer.value


def is_window(handle: int) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = [ctypes.c_void_p]
    user32.IsWindow.restype = ctypes.c_int
    return bool(user32.IsWindow(ctypes.c_void_p(handle)))


def is_window_visible(handle: int) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_int
    return bool(user32.IsWindowVisible(ctypes.c_void_p(handle)))


def show_window(handle: int, command: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_int
    user32.ShowWindow(ctypes.c_void_p(handle), command)
