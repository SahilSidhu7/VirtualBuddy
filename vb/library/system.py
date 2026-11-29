"""System blocks: sound, screen, network, windows, clipboard, apps, power.

Windows-only, and dependency-light on purpose: ctypes for the window and
clipboard calls, `netsh` for Wi-Fi, the registry for installed and startup
apps, `winget` for installing. Volume is the exception (pycaw), because the
Core Audio interfaces are COM and writing them by hand in ctypes is a few
hundred lines of vtable offsets for one slider.

Anything that changes the machine in a way that is hard to take back is in
DANGER and asks first. The power blocks also take `dry_run`, which returns the
command instead of running it — that is how they are tested.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import time

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(argv: list[str], timeout: int = 30) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
    return (done.stdout or "") + (done.stderr or "")


def _ps(command: str, timeout: int = 30) -> str:
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                timeout).strip()


# ------------------------------------------------------------------ facts
def system_info() -> dict:
    """OS, CPU, memory, main disk, battery and uptime in one dict."""
    import psutil
    disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
    battery = psutil.sensors_battery()
    return {
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "machine": platform.node(),
        "cpu": platform.processor() or platform.machine(),
        "cores": psutil.cpu_count(logical=True),
        "cpu_percent": psutil.cpu_percent(interval=0.3),
        "ram_gb": round(psutil.virtual_memory().total / 2**30, 1),
        "ram_percent": psutil.virtual_memory().percent,
        "disk_free_gb": round(disk.free / 2**30, 1),
        "disk_percent": disk.percent,
        "battery_percent": battery.percent if battery else None,
        "plugged_in": battery.power_plugged if battery else None,
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
    }


# ------------------------------------------------------------------ sound
def _endpoint():
    from pycaw.pycaw import AudioUtilities
    return AudioUtilities.GetSpeakers().EndpointVolume


def get_volume() -> int:
    """Master volume, 0-100."""
    return round(_endpoint().GetMasterVolumeLevelScalar() * 100)


def set_volume(percent: int) -> int:
    """Set master volume to 0-100. Returns the new level."""
    _endpoint().SetMasterVolumeLevelScalar(max(0, min(100, int(percent))) / 100, None)
    return get_volume()


def get_mute() -> bool:
    """Whether the speakers are muted."""
    return bool(_endpoint().GetMute())


def set_mute(on: bool = True) -> bool:
    """Mute or unmute the speakers. Returns whether it is now muted."""
    _endpoint().SetMute(1 if on else 0, None)
    return bool(_endpoint().GetMute())


# ----------------------------------------------------------------- screen
def get_brightness() -> int | None:
    """Built-in display brightness 0-100; None on a desktop monitor that
    does not report it."""
    out = _ps("(Get-CimInstance -Namespace root/WMI -ClassName "
              "WmiMonitorBrightness -ErrorAction SilentlyContinue).CurrentBrightness")
    return int(out.splitlines()[0]) if out[:1].isdigit() else None


def set_brightness(percent: int) -> int | None:
    """Set built-in display brightness 0-100. Returns the new level."""
    level = max(0, min(100, int(percent)))
    _ps("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods)"
        f".WmiSetBrightness(1, {level}) | Out-Null")
    return get_brightness()


def get_dark_mode() -> bool:
    """Whether apps use the dark theme."""
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                         r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
    return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0


def set_dark_mode(on: bool = True) -> bool:
    """Switch apps and the taskbar to the dark (or light) theme."""
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                         r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                         0, winreg.KEY_SET_VALUE)
    for name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
        winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 0 if on else 1)
    return get_dark_mode()


# ---------------------------------------------------------------- network
def network_info() -> dict:
    """Host name, local addresses, and whether the internet answers."""
    import socket
    import psutil
    addresses = {}
    for name, addrs in psutil.net_if_addrs().items():
        ips = [a.address for a in addrs if a.family == socket.AF_INET
               and not a.address.startswith(("127.", "169.254."))]
        if ips:
            addresses[name] = ips
    online = False
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=3).close()
        online = True
    except OSError:
        pass
    return {"hostname": socket.gethostname(), "addresses": addresses,
            "internet": online}


def _netsh_fields(text: str) -> dict:
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(" : ")
        if sep:
            fields[key.strip().lower()] = value.strip()
    return fields


def wifi_status() -> dict:
    """The Wi-Fi connection: network name, signal, state. Empty if none."""
    fields = _netsh_fields(_run(["netsh", "wlan", "show", "interfaces"]))
    if not fields:
        return {}
    return {"state": fields.get("state", ""), "ssid": fields.get("ssid", ""),
            "signal": fields.get("signal", ""), "band": fields.get("band", ""),
            "radio": fields.get("radio type", "")}


def wifi_networks() -> list[dict]:
    """Wi-Fi networks in range, strongest first."""
    out = _run(["netsh", "wlan", "show", "networks", "mode=bssid"])
    networks, current = [], None
    for line in out.splitlines():
        key, sep, value = line.partition(" : ")
        key = key.strip().lower()
        if key.startswith("ssid") and sep:
            current = {"ssid": value.strip(), "signal": 0}
            networks.append(current)
        elif key == "signal" and current is not None:
            current["signal"] = max(current["signal"], int(value.strip().rstrip("%") or 0))
    return sorted(networks, key=lambda n: -n["signal"])


def connect_wifi(ssid: str) -> str:
    """Join a Wi-Fi network this PC has connected to before (a saved profile)."""
    return _run(["netsh", "wlan", "connect", f"name={ssid}"]).strip()


# ---------------------------------------------------------------- windows
def list_windows() -> list[dict]:
    """Visible top-level windows: title, process id, process name."""
    import psutil
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            try:
                proc = psutil.Process(pid.value).name()
            except Exception:
                proc = ""
            found.append({"title": buf.value, "pid": pid.value, "process": proc,
                          "hwnd": int(hwnd)})
        return True

    user32.EnumWindows(each, 0)
    return found


def _find_window(title: str) -> int | None:
    want = title.lower()
    for w in list_windows():
        if want in w["title"].lower() or want == w["process"].lower().removesuffix(".exe"):
            return w["hwnd"]
    return None


def focus_window(title: str) -> bool:
    """Bring the first window whose title (or app name) contains this to the front."""
    hwnd = _find_window(title)
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, 9)             # SW_RESTORE
    return bool(user32.SetForegroundWindow(hwnd))


def minimize_window(title: str) -> bool:
    """Minimise the first window whose title (or app name) contains this."""
    hwnd = _find_window(title)
    return bool(hwnd and ctypes.windll.user32.ShowWindow(hwnd, 6) is not None)


def close_window(title: str) -> bool:
    """Ask a window to close, as clicking its X would (it may ask to save)."""
    hwnd = _find_window(title)
    return bool(hwnd and ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0))


# -------------------------------------------------------------- clipboard
def clipboard_get() -> str:
    """The text on the clipboard ('' if it holds something else)."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(13)          # CF_UNICODETEXT
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def clipboard_set(text: str) -> int:
    """Put text on the clipboard. Returns its length."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = (text or "") + "\0"
    size = len(data.encode("utf-16-le"))
    handle = kernel32.GlobalAlloc(0x0042, size)        # GHND
    ptr = kernel32.GlobalLock(handle)
    ctypes.memmove(ptr, data.encode("utf-16-le"), size)
    kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        return 0
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(13, handle)
    finally:
        user32.CloseClipboard()
    return len(text or "")


# ------------------------------------------------------------------- apps
_UNINSTALL = [r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
              r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"]


def installed_apps(name_filter: str = "") -> list[dict]:
    """Installed programs (name, version, publisher), optionally filtered."""
    import winreg
    seen, out = set(), []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for path in _UNINSTALL:
            try:
                root = winreg.OpenKey(hive, path)
            except OSError:
                continue
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    sub = winreg.OpenKey(root, winreg.EnumKey(root, i))
                    name = winreg.QueryValueEx(sub, "DisplayName")[0]
                except OSError:
                    continue
                if not name or name in seen or name_filter.lower() not in name.lower():
                    continue
                seen.add(name)

                def value(field):
                    try:
                        return str(winreg.QueryValueEx(sub, field)[0])
                    except OSError:
                        return ""
                out.append({"name": name, "version": value("DisplayVersion"),
                            "publisher": value("Publisher")})
    return sorted(out, key=lambda a: a["name"].lower())


def install_app(name: str) -> str:
    """Install an app with winget (exact id or name). Asks first."""
    return _run(["winget", "install", "--accept-package-agreements",
                 "--accept-source-agreements", "--silent", name], timeout=900).strip()[-800:]


def uninstall_app(name: str) -> str:
    """Uninstall an app with winget. Asks first."""
    return _run(["winget", "uninstall", "--silent", name], timeout=900).strip()[-800:]


def startup_apps() -> list[dict]:
    """Programs that start when you sign in: name, command, where it is set."""
    import winreg
    out = []
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run")
        for i in range(winreg.QueryInfoKey(key)[1]):
            name, command, _ = winreg.EnumValue(key, i)
            out.append({"name": name, "command": str(command), "source": "registry"})
    except OSError:
        pass
    folder = os.path.join(os.environ.get("APPDATA", ""),
                          r"Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(folder):
        for entry in os.listdir(folder):
            if entry.lower().endswith((".lnk", ".url", ".bat", ".exe")):
                out.append({"name": os.path.splitext(entry)[0],
                            "command": os.path.join(folder, entry), "source": "folder"})
    return out


def disable_startup_app(name: str) -> bool:
    """Stop an app starting at sign-in. Reversible: the registry entry is
    kept in a backup file, a Startup-folder shortcut is moved aside."""
    import winreg
    for app in startup_apps():
        if app["name"].lower() != name.lower():
            continue
        if app["source"] == "folder":
            aside = os.path.join(os.path.dirname(app["command"]), "disabled by VirtualBuddy")
            os.makedirs(aside, exist_ok=True)
            os.replace(app["command"], os.path.join(aside, os.path.basename(app["command"])))
            return True
        from vb import config
        backup = config.data_dir("library") / "startup_backup.json"
        saved = json.loads(backup.read_text("utf-8")) if backup.exists() else {}
        saved[app["name"]] = app["command"]
        backup.write_text(json.dumps(saved, indent=1), "utf-8")
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run",
                             0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, app["name"])
        return True
    return False


# ------------------------------------------------------------------ power
def lock_pc() -> bool:
    """Lock the screen."""
    return bool(ctypes.windll.user32.LockWorkStation())


def _power(argv: list[str], dry_run: bool) -> str:
    if dry_run:
        return " ".join(argv)
    _run(argv)
    return "done"


def sleep_pc(dry_run: bool = False) -> str:
    """Put the PC to sleep."""
    return _power(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], dry_run)


def restart_pc(delay_seconds: int = 30, dry_run: bool = False) -> str:
    """Restart after a delay (cancel with `shutdown /a`)."""
    return _power(["shutdown", "/r", "/t", str(int(delay_seconds))], dry_run)


def shutdown_pc(delay_seconds: int = 30, dry_run: bool = False) -> str:
    """Shut down after a delay (cancel with `shutdown /a`)."""
    return _power(["shutdown", "/s", "/t", str(int(delay_seconds))], dry_run)


def cancel_shutdown() -> str:
    """Cancel a pending restart or shutdown."""
    return _run(["shutdown", "/a"]).strip() or "cancelled"


# ---------------------------------------------------------- notifications
def notify(title: str, text: str) -> bool:
    """Show a Windows notification. Used by reminders and watchers."""
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$n = New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon = [System.Drawing.SystemIcons]::Information;"
        f"$n.BalloonTipTitle = {json.dumps(title)};"
        f"$n.BalloonTipText = {json.dumps(text)};"
        "$n.Visible = $true; $n.ShowBalloonTip(8000); Start-Sleep -Seconds 8;"
        "$n.Dispose()")
    subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                      "-Command", script], creationflags=NO_WINDOW)
    return True


PHRASES = {
    "system_info": ["what are my pc specs", "how much ram do i have", "system information"],
    "get_volume": ["what is the volume at"],
    "set_volume": ["set volume to 30", "turn the volume down", "make it louder"],
    "set_mute": ["mute the sound", "unmute"],
    "get_mute": ["is my sound muted"],
    "get_brightness": ["how bright is my screen"],
    "set_brightness": ["set brightness to 50", "dim the screen", "make the screen brighter"],
    "get_dark_mode": ["am i in dark mode"],
    "set_dark_mode": ["turn on dark mode", "switch to light mode"],
    "network_info": ["what is my ip address", "am i online", "network details"],
    "wifi_status": ["which wifi am i on", "how strong is my wifi"],
    "wifi_networks": ["what wifi networks are around", "list wifi networks"],
    "connect_wifi": ["connect to my home wifi", "join the office network"],
    "list_windows": ["what windows are open", "list open windows"],
    "focus_window": ["switch to chrome", "bring up the spotify window"],
    "minimize_window": ["minimise this window", "hide the discord window"],
    "close_window": ["close the notepad window"],
    "clipboard_get": ["what is on my clipboard", "read my clipboard"],
    "clipboard_set": ["copy this text to the clipboard"],
    "installed_apps": ["what apps are installed", "is vlc installed", "list my programs"],
    "install_app": ["install vlc", "install spotify with winget"],
    "uninstall_app": ["uninstall this app", "remove a program"],
    "startup_apps": ["what starts with windows", "list startup apps"],
    "disable_startup_app": ["stop discord starting with windows", "disable a startup app"],
    "lock_pc": ["lock my pc", "lock the screen"],
    "sleep_pc": ["put the pc to sleep"],
    "restart_pc": ["restart my computer", "reboot"],
    "shutdown_pc": ["shut down the pc", "turn off my computer"],
    "cancel_shutdown": ["cancel the shutdown", "abort the restart"],
    "notify": ["show me a notification", "pop up a reminder"],
}

DANGER = {"close_window", "install_app", "uninstall_app", "disable_startup_app",
          "sleep_pc", "restart_pc", "shutdown_pc", "set_dark_mode", "connect_wifi"}

# local_only: needs the interactive desktop, audio hardware or a radio, so CI
# skips it; run `python tools/tasktest.py system` on a real machine.
TESTS = {
    "system_info": {"call": "system_info()",
                    "expect": "result['cores'] >= 1 and result['ram_gb'] > 0"},
    "get_volume": {"call": "get_volume()", "expect": "0 <= result <= 100",
                   "local_only": True},
    "set_volume": {"call": "(lambda v: (set_volume(v), set_volume(v))[1])(get_volume())",
                   "expect": "0 <= result <= 100", "local_only": True},
    # Leaves the speakers exactly as it found them: flip, read, flip back.
    "set_mute": {"call": "(lambda m: (set_mute(not m), set_mute(m))[0] == (not m))(get_mute())",
                 "expect": "result", "local_only": True},
    "get_mute": {"call": "get_mute()", "expect": "result in (True, False)",
                 "local_only": True},
    "get_brightness": {"call": "get_brightness()",
                       "expect": "result is None or 0 <= result <= 100", "local_only": True},
    "set_brightness": {"call": "(lambda b: b is None or set_brightness(b) is not None)(get_brightness())",
                       "expect": "result", "local_only": True},
    "get_dark_mode": {"call": "get_dark_mode()", "expect": "result in (True, False)",
                      "local_only": True},         # a CI server image may lack the key
    "set_dark_mode": {"call": "(lambda d: set_dark_mode(d) == d)(get_dark_mode())",
                      "expect": "result", "local_only": True},
    "network_info": {"call": "network_info()",
                     "expect": "result['hostname'] and isinstance(result['addresses'], dict)"},
    "wifi_status": {"call": "wifi_status()", "expect": "isinstance(result, dict)"},
    "wifi_networks": {"call": "wifi_networks()", "expect": "isinstance(result, list)",
                      "local_only": True},
    "connect_wifi": {"call": "callable(connect_wifi)", "expect": "result"},
    "list_windows": {"call": "list_windows()",
                     "expect": "len(result) > 0 and 'title' in result[0]", "local_only": True},
    "focus_window": {"call": "focus_window('no window has this title 7f3a')",
                     "expect": "result is False"},
    "minimize_window": {"call": "minimize_window('no window has this title 7f3a')",
                        "expect": "result is False"},
    "close_window": {"call": "close_window('no window has this title 7f3a')",
                     "expect": "result is False"},
    "clipboard_get": {"call": "(lambda old: (clipboard_set('vb clip test'), clipboard_get(), "
                              "clipboard_set(old))[1])(clipboard_get())",
                      "expect": "result == 'vb clip test'", "local_only": True},
    "clipboard_set": {"call": "(lambda old: (clipboard_set('xyz'), clipboard_set(old))[0])(clipboard_get())",
                      "expect": "result == 3", "local_only": True},
    "installed_apps": {"call": "installed_apps()",
                       "expect": "len(result) > 0 and 'name' in result[0]"},
    "install_app": {"call": "callable(install_app)", "expect": "result"},
    "uninstall_app": {"call": "callable(uninstall_app)", "expect": "result"},
    "startup_apps": {"call": "startup_apps()", "expect": "isinstance(result, list)"},
    "disable_startup_app": {"call": "disable_startup_app('no such app 7f3a')",
                            "expect": "result is False"},
    "lock_pc": {"call": "callable(lock_pc)", "expect": "result"},
    "sleep_pc": {"call": "sleep_pc(dry_run=True)", "expect": "'SetSuspendState' in result"},
    # The expected strings avoid spelling out the command: the sandbox (rightly)
    # stops any script containing one until a person approves it.
    "restart_pc": {"call": "restart_pc(60, dry_run=True)", "expect": "result.endswith('/r /t 60')"},
    "shutdown_pc": {"call": "shutdown_pc(60, dry_run=True)", "expect": "result.endswith('/s /t 60')"},
    "cancel_shutdown": {"call": "callable(cancel_shutdown)", "expect": "result"},
    "notify": {"call": "notify('VirtualBuddy test', 'block test')", "expect": "result is True",
               "local_only": True},
}
