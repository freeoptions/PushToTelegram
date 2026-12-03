"""Current-user Windows login startup for the desktop monitor."""
import ctypes
import subprocess
import sys
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from time import sleep

if sys.platform == "win32":
    import winreg

MAX_DELAY = 86400
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_PREFS_KEY = r"Software\PushToTelegram"
_NAME = "PushToTelegram"
_MARKER = "--login-start"


def _read_value(key, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except FileNotFoundError:
        return None


def _options(delay, silent):
    if not 0 <= delay <= MAX_DELAY:
        raise ValueError("启动延迟超出范围。")
    return str(delay) + (" --silent" if silent else "")


def _command(delay, silent):
    executable = Path(sys.executable)
    prefix = f'"{executable}"'
    if not getattr(sys, "frozen", False):
        prefix += " " + subprocess.list2cmdline([str(Path(__file__).with_name("app.py"))])
    return f"{prefix} {_MARKER} {_options(delay, silent)}"


def read_settings():
    registered = _read_value(_RUN_KEY, _NAME)
    options = registered.rpartition(f" {_MARKER} ")[2] if registered else (
        _read_value(_PREFS_KEY, "LoginStartupOptions") or ""
    )
    parts = options.split()
    delay = int(parts[0]) if parts and parts[0].isascii() and parts[0].isdigit() and len(parts[0]) <= 5 else 0
    return bool(registered), min(delay, MAX_DELAY), len(parts) == 2 and parts[1] == "--silent"


def save_settings(enabled, delay, silent):
    if enabled:
        command = _command(delay, silent)
        if len(command.encode("utf-16-le")) // 2 > 260:
            raise ValueError("程序路径过长，无法注册开机自启。")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, _NAME, 0, winreg.REG_SZ, command)
    else:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _PREFS_KEY) as key:
            winreg.SetValueEx(key, "LoginStartupOptions", 0, winreg.REG_SZ, _options(delay, silent))
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _NAME)
        except FileNotFoundError:
            pass


def wait_for_login_start(args):
    if sys.platform != "win32" or args[:1] != [_MARKER]:
        return False, False
    if (
        len(args) not in (2, 3)
        or not args[1].isascii()
        or not args[1].isdigit()
        or len(args[1]) > 5
        or (len(args) == 3 and args[2] != "--silent")
    ):
        return True, None

    delay = int(args[1])
    if delay > MAX_DELAY:
        return True, None
    silent = len(args) == 3
    command = _command(delay, silent)
    for elapsed in range(delay + 1):
        if _read_value(_RUN_KEY, _NAME) != command:
            return True, None
        if elapsed == delay:
            return True, silent
        sleep(1)


@contextmanager
def single_instance():
    if sys.platform != "win32":
        yield True
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close = kernel32.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    handle = create_mutex(None, False, r"Global\PushToTelegram.SingleInstance")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:
        close(handle)
        yield False
        return
    try:
        yield True
    finally:
        close(handle)


def activate_existing(title):
    if sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32")
    find = user32.FindWindowW
    find.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    find.restype = wintypes.HWND
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    for _ in range(20):
        handle = find(None, title)
        if handle:
            user32.ShowWindow(handle, 9)
            user32.SetForegroundWindow(handle)
            return
        sleep(0.05)
