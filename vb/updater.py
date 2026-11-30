"""Updating VirtualBuddy from its GitHub releases.

Three modes, set by `update_mode` in the config:

    auto   check on start and once a day; install a new version quietly
    ask    check the same way, but offer it with a button (the default)
    off    never check on its own

"Check for updates" in the sprite's menu, or asking "update yourself", checks
right away whatever the mode.

Installing is the release's own installer, run silently: it replaces the app
in place (same AppId), and the installer starts the new version when it is
done. The download is checked against the SHA-256 digest GitHub publishes for
every release asset before anything runs, and only this repository's releases
are ever fetched.

A copy running from source has no installer to run, so it is told to
`git pull` instead.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPO = "SahilSidhu7/VirtualBuddy"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET = "VirtualBuddy-Setup.exe"
CHECK_EVERY = 24 * 3600
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class Release:
    version: str
    notes: str
    url: str
    size: int
    sha256: str

    def summary(self) -> str:
        return f"VirtualBuddy {self.version} is out ({self.size / 2**20:.0f} MB)."


def current() -> str:
    from vb import __version__
    return __version__


def parse(version: str) -> tuple[int, ...]:
    """"v0.11.1" -> (0, 11, 1). Anything unparseable sorts lowest."""
    parts = []
    for piece in version.lstrip("vV").split("."):
        digits = "".join(c for c in piece if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


last_error = ""
PAGE = f"https://github.com/{REPO}/releases/latest"


def latest(timeout: float = 15) -> Release | None:
    """The newest published release (drafts and pre-releases excluded by
    GitHub's /latest), or None — and then `last_error` says why.

    Two ways to ask, because the first can fail on its own: GitHub's API
    allows 60 unsigned requests an hour per address, and a shared or busy
    connection runs out. Version 0.11.1 then reported "you have the latest
    version" on a machine two releases behind. The release page itself is
    not rate-limited: it redirects to the newest tag, and the installer's
    address follows from the tag.
    """
    global last_error
    last_error = ""
    try:
        return _from_api(timeout)
    except Exception as exc:
        api_problem = _describe(exc)
    try:
        release = _from_page(timeout)
        if release:
            return release
        last_error = f"GitHub's API failed ({api_problem}) and the release page had no installer."
    except Exception as exc:
        last_error = f"GitHub's API failed ({api_problem}); the release page failed too ({_describe(exc)})."
    return None


def _describe(exc: Exception) -> str:
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0":
            return "rate limit reached for this connection"
        return f"HTTP {exc.code}"
    reason = getattr(exc, "reason", None)
    return f"{type(exc).__name__}: {reason or exc}"[:160]


def _from_api(timeout: float) -> Release | None:
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "VirtualBuddy-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    asset = next((a for a in data.get("assets") or [] if a.get("name") == ASSET), None)
    if not asset:
        raise RuntimeError("the latest release has no installer attached yet")
    digest = (asset.get("digest") or "").removeprefix("sha256:")
    return Release(version=data.get("tag_name", "").lstrip("v"),
                   notes=(data.get("body") or "")[:2000],
                   url=asset["browser_download_url"], size=int(asset.get("size") or 0),
                   sha256=digest)


def _from_page(timeout: float) -> Release | None:
    """The fallback: follow /releases/latest to its tag, then size the
    installer with a HEAD request. No checksum this way, so the download is
    checked for size only — it still comes over HTTPS from github.com."""
    req = urllib.request.Request(PAGE, method="HEAD",
                                 headers={"User-Agent": "VirtualBuddy-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        final = r.geturl()
    if "/releases/tag/" not in final:
        return None
    tag = final.rsplit("/releases/tag/", 1)[1].strip("/")
    url = f"https://github.com/{REPO}/releases/download/{tag}/{ASSET}"
    head = urllib.request.Request(url, method="HEAD",
                                  headers={"User-Agent": "VirtualBuddy-updater"})
    with urllib.request.urlopen(head, timeout=timeout) as r:
        size = int(r.headers.get("Content-Length") or 0)
    return Release(version=tag.lstrip("v"), notes="", url=url, size=size, sha256="")


def available() -> Release | None:
    """A release newer than this copy, or None."""
    release = latest()
    if release and parse(release.version) > parse(current()):
        return release
    return None


# ------------------------------------------------------------- installing
def _keep_bundled_key() -> None:
    """A test build carries its API key inside the program. The public
    installer does not, so before replacing the program the key is copied to
    .env in the data folder, where the new version will find it."""
    from vb import config, provider
    env = config.HOME / ".env"
    if env.exists() and "NVIDIA_API_KEY=" in env.read_text("utf-8", errors="ignore"):
        return
    try:
        from vb import _bundled_key            # type: ignore[attr-defined]
        key = getattr(_bundled_key, "KEY", "")
    except ImportError:
        return
    if key and provider.api_key() == key:
        config.HOME.mkdir(parents=True, exist_ok=True)
        with open(env, "a", encoding="utf-8") as fh:
            fh.write(f"\nNVIDIA_API_KEY={key}\n")


def download(release: Release, on_progress=None) -> Path:
    """Fetch the installer and check its digest. Raises if it does not match."""
    folder = Path(tempfile.mkdtemp(prefix="vb-update-"))
    target = folder / ASSET
    req = urllib.request.Request(release.url, headers={"User-Agent": "VirtualBuddy-updater"})
    digest = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(target, "wb") as fh:
        while chunk := r.read(1 << 16):
            fh.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if on_progress and release.size:
                on_progress(f"Downloading {release.version}… {100 * done // release.size}%")
    if release.sha256 and digest.hexdigest() != release.sha256:
        target.unlink(missing_ok=True)
        raise RuntimeError("The download did not match its published checksum; not installing it.")
    if release.size and done != release.size:
        raise RuntimeError("The download was incomplete; not installing it.")
    return target


def install(installer: Path) -> None:
    """Run the installer silently and let it restart the app. The caller
    quits right after this returns."""
    _keep_bundled_key()
    subprocess.Popen([str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                      "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"],
                     creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
                     close_fds=True)


_started: list = []


def on_started(fn) -> None:
    """The app registers how to quit once an installer is running, so the
    installer can replace its files — whoever started the update."""
    _started.append(fn)


def _announce(release: Release) -> None:
    for fn in list(_started):
        try:
            fn(release)
        except Exception:
            pass


def update_now(on_progress=None) -> tuple[bool, str]:
    """Check, download and start installing. (started, message)."""
    if not frozen():
        return False, "This copy runs from source; update it with `git pull`."
    release = available()
    if not release:
        if last_error:
            return False, f"I couldn't check for updates: {last_error}"
        return False, f"You have the latest version ({current()})."
    installer = download(release, on_progress)
    install(installer)
    _announce(release)
    return True, f"Installing {release.version}. I'll be back in a moment."


def install_release(release: Release, on_progress=None) -> str:
    """Install a release already found (the panel's Install button)."""
    install(download(release, on_progress))
    _announce(release)
    return f"Installing {release.version}. I'll be back in a moment."


# ------------------------------------------------------------- scheduling
def _stamp() -> Path:
    from vb import config
    return config.data_dir() / "last_update_check"


def due() -> bool:
    try:
        return time.time() - float(_stamp().read_text()) > CHECK_EVERY
    except (OSError, ValueError):
        return True


def start(on_found) -> None:
    """Background checks for the app: on start (if a day has passed) and
    daily after. `on_found(release)` is called in "ask" mode; in "auto" mode
    the installer is started and `on_started` listeners quit the app."""
    from vb import config

    def loop():
        while True:
            mode = (config.get("update_mode") or "ask").lower()
            if mode != "off" and frozen() and due():
                try:
                    _stamp().write_text(str(time.time()))
                    release = available()
                    if release and mode == "auto":
                        install_release(release)
                        return
                    if release:
                        on_found(release)
                except Exception:
                    pass
            time.sleep(3600)

    threading.Thread(target=loop, daemon=True, name="updater").start()
