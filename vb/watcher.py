"""The app's background check for folder rules and page watches.

Every minute while VirtualBuddy runs: apply the folder rules, check the page
watches that are due, and show a notification for anything that happened.
The rules themselves are blocks in `vb/library/automation.py`; this is only
the clock. Scheduled jobs are not here — Windows Task Scheduler runs those,
whether or not the app is open.
"""
from __future__ import annotations

import threading
import time

INTERVAL = 60
_stop = threading.Event()


def _tick() -> None:
    from vb.library import automation
    from vb.library.system import notify
    if not automation.list_rules():
        return
    moved = automation.apply_folder_rules()
    if moved:
        notify("Folder rule", f"Moved {len(moved)} file"
               f"{'s' if len(moved) != 1 else ''}, e.g. {moved[0].rsplit(chr(92), 1)[-1]}")
    for hit in automation.check_page_watches():
        notify("Page watch", f"{hit['url']} {hit['why']}")


def start() -> None:
    def loop():
        while not _stop.wait(INTERVAL):
            try:
                _tick()
            except Exception:
                continue                  # one bad rule must not stop the clock
    threading.Thread(target=loop, daemon=True, name="watcher").start()


def stop() -> None:
    _stop.set()
