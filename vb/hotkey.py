"""A global hotkey, so the buddy is one keypress away from any app.

Win32 `RegisterHotKey`, through ctypes, on a thread of its own with a message
loop: the hotkey's WM_HOTKEY message goes to the thread that registered it,
and Tk's own loop never sees it. No dependency — `keyboard` and `pynput` both
install low-level hooks that see every keystroke, which is a lot of trust for
one shortcut, and antivirus software flags them for exactly that reason.

The default is Alt+Shift+Space. Alt+Space is taken twice over: Windows uses it
for the window menu and PowerToys Run claims it too. When the combination is
already registered by another program, `start` says so instead of failing
silently, because a shortcut that does nothing looks like a broken app.
"""
from __future__ import annotations

import sys
import threading
from typing import Callable

MOD = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004,
       "win": 0x0008}
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HOTKEY_ID = 0xB0D1
KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B,
        "backquote": 0xC0, "`": 0xC0, "/": 0xBF, ".": 0xBE}
KEYS.update({f"f{n}": 0x6F + n for n in range(1, 13)})

_thread_id: int | None = None
_registered = threading.Event()
_error = ""


def parse(combo: str) -> tuple[int, int] | None:
    """"alt+shift+space" -> (modifiers, virtual key). None if malformed."""
    mods, key = 0, None
    for part in (combo or "").lower().replace(" ", "").split("+"):
        if part in MOD:
            mods |= MOD[part]
        elif part in KEYS:
            key = KEYS[part]
        elif len(part) == 1 and part.isalnum():
            key = ord(part.upper())
        else:
            return None
    return (mods, key) if key is not None and mods else None


def start(combo: str, on_press: Callable[[], None]) -> tuple[bool, str]:
    """Register the hotkey and listen for it. (ok, message for the user).

    `on_press` runs on the hotkey thread; the caller marshals it onto Tk.
    """
    global _error
    if sys.platform != "win32":
        return False, "Global hotkeys are only supported on Windows."
    parsed = parse(combo)
    if not parsed:
        return False, f"“{combo}” is not a hotkey I understand. Try alt+shift+space."
    _error = ""
    _registered.clear()
    threading.Thread(target=_loop, args=(*parsed, on_press), daemon=True,
                     name="hotkey").start()
    _registered.wait(timeout=3)
    if _error:
        return False, _error
    return True, f"{combo.title()} opens the command bar."


def _loop(mods: int, key: int, on_press: Callable[[], None]) -> None:
    global _thread_id, _error
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    _thread_id = kernel32.GetCurrentThreadId()
    if not user32.RegisterHotKey(None, HOTKEY_ID, mods | MOD_NOREPEAT, key):
        code = kernel32.GetLastError()
        # 1409 is the real conflict. 1459 means this process is not on the
        # user's desktop at all (started from a service or a remote shell),
        # where *every* combination fails — calling that "already used"
        # would send the user hunting for a program that does not exist.
        _error = ("That shortcut is already used by another program. Set a "
                  "different one under \"hotkey\" in the config."
                  if code == 1409 else
                  f"Windows would not register the shortcut (error {code}). "
                  "Start VirtualBuddy from your own desktop session.")
        _registered.set()
        return
    _registered.set()
    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                try:
                    on_press()
                except Exception:
                    pass
    finally:
        user32.UnregisterHotKey(None, HOTKEY_ID)


def stop() -> None:
    """Unregister by ending the hotkey thread's message loop."""
    if _thread_id and sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.PostThreadMessageW(_thread_id, WM_QUIT, 0, 0)


# ------------------------------------------------------------------ focus
def foreground() -> int:
    """The window that has focus now, so it can be given back afterwards."""
    if sys.platform != "win32":
        return 0
    import ctypes
    return ctypes.windll.user32.GetForegroundWindow() or 0


def focus(widget) -> None:
    """Bring a Tk toplevel to the front and give it the keyboard.

    `focus_force` alone is not enough when another app is in front: Windows
    only lets a process take the foreground under conditions, and a hotkey
    press is one of them — but the window handle has to be the top-level one,
    not the Tk frame inside it that `winfo_id` returns.
    """
    widget.lift()
    widget.attributes("-topmost", True)
    if sys.platform == "win32":
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = user32.GetAncestor(widget.winfo_id(), 2) or widget.winfo_id()
        user32.ShowWindow(hwnd, 5)                       # SW_SHOW
        user32.SetForegroundWindow(hwnd)
    widget.focus_force()


def work_area() -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) of the monitor under the mouse, minus the
    taskbar. None when it cannot be asked, and the caller falls back to the
    primary screen. Arithmetic on Tk's screen size misplaces the bar on any
    setup whose monitors differ in size or sit above one another."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32 = ctypes.windll.user32
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        point.x = point.y = 0
    monitor = user32.MonitorFromPoint(point, 1)          # MONITOR_DEFAULTTOPRIMARY
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def restore(hwnd: int) -> None:
    if hwnd and sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.SetForegroundWindow(hwnd)
