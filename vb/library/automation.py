"""Automation blocks: schedules, reminders, folder rules, page watches, briefing.

Two kinds of "later":

* **Scheduled** — a time. Windows Task Scheduler runs it, so it happens even
  when VirtualBuddy is closed (`vb/schedule.py`). Reminders are scheduled jobs
  whose request starts with "remind:", which the headless runner turns into a
  notification instead of an agent run.
* **Watched** — a condition. A file landing in a folder, a web page changing.
  Rules live in `~/.virtualbuddy/library/rules.json`, and the app's watcher
  thread (`vb/watcher.py`) applies them every minute while it is running. The
  same check is a plain block, `apply_folder_rules()`, so it can also be run on
  demand or tested without the app.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path


# -------------------------------------------------------------- schedules
def schedule_request(request: str, daily: str = "", every_hours: int = 0,
                     once_at: str = "", name: str = "") -> str:
    """Run a request later: daily at "09:00", every N hours, or once at
    "2026-12-01 14:30". The result goes to the inbox. Returns the job name."""
    from vb import schedule
    name = name or "vb-" + uuid.uuid4().hex[:6]
    ok, message = schedule.schedule(name, request, daily=daily, hourly=every_hours,
                                    once_at=once_at)
    if not ok:
        raise RuntimeError(message)
    return name


def remind_me(text: str, at: str = "", daily: str = "") -> str:
    """Remind the user with a notification: once at "2026-12-01 14:30", or
    daily at "09:00". `text` is what to remind them of. Returns the job name."""
    return schedule_request(f"remind: {text}", daily=daily, once_at=at,
                            name="remind-" + uuid.uuid4().hex[:6])


def list_jobs() -> list[dict]:
    """Everything scheduled: name, what it does, when it next runs."""
    from vb import schedule
    return [{"name": j.name, "request": j.request, "next": j.next_run,
             "status": j.when} for j in schedule.jobs()]


def cancel_job(name: str) -> bool:
    """Remove a scheduled job or reminder."""
    from vb import schedule
    return schedule.unschedule(name)[0]


def inbox(unread_only: bool = True) -> list[dict]:
    """Results of scheduled jobs that ran while you were away."""
    from vb import schedule
    return schedule.unread() if unread_only else schedule.unread() + []


# ------------------------------------------------------------------ rules
def _rules_path() -> Path:
    override = os.environ.get("VB_RULES_FILE")
    if override:
        return Path(override)
    from vb import config
    return config.data_dir("library") / "rules.json"


def _load_rules() -> list[dict]:
    try:
        return json.loads(_rules_path().read_text("utf-8"))
    except (OSError, ValueError):
        return []


def _save_rules(rules: list[dict]) -> None:
    _rules_path().write_text(json.dumps(rules, indent=1), "utf-8")


def add_folder_rule(folder: str, pattern: str, dest_folder: str,
                    older_than_minutes: int = 1) -> str:
    """When files matching `pattern` ("*.pdf;*.docx") appear in `folder`,
    move them to `dest_folder`. Files younger than `older_than_minutes` are
    left alone, so a download still in progress is not snatched mid-write.
    Returns the rule id."""
    rule = {"id": uuid.uuid4().hex[:6], "kind": "folder", "folder": folder,
            "pattern": pattern, "dest": dest_folder,
            "older_than_minutes": older_than_minutes}
    rules = _load_rules()
    rules.append(rule)
    _save_rules(rules)
    return rule["id"]


def watch_page(url: str, contains: str = "", every_minutes: int = 60) -> str:
    """Tell me when a web page changes — or, with `contains`, when that text
    appears on it. Returns the rule id."""
    rule = {"id": uuid.uuid4().hex[:6], "kind": "page", "url": url,
            "contains": contains, "every_minutes": every_minutes,
            "last_hash": "", "last_check": 0}
    rules = _load_rules()
    rules.append(rule)
    _save_rules(rules)
    return rule["id"]


def list_rules() -> list[dict]:
    """Every folder rule and page watch."""
    return _load_rules()


def remove_rule(rule_id: str) -> bool:
    """Delete a folder rule or page watch by id."""
    rules = _load_rules()
    kept = [r for r in rules if r["id"] != rule_id]
    _save_rules(kept)
    return len(kept) < len(rules)


def apply_folder_rules() -> list[str]:
    """Run every folder rule once. Returns the paths of the files moved."""
    from vb.library.files import list_files, move_files
    moved = []
    for rule in _load_rules():
        if rule.get("kind") != "folder":
            continue
        try:
            fresh = list_files(rule["folder"], rule["pattern"],
                               older_than_days=rule.get("older_than_minutes", 1) / 1440)
        except OSError:
            continue
        if fresh:
            moved += move_files(fresh, rule["dest"])
    return moved


def _page_text(url: str) -> str:
    if os.path.exists(url):                       # a local file: used by tests
        return Path(url).read_text("utf-8", errors="replace")
    from vb.web import fetch
    return fetch.get(url, allow_browser=False).text or ""


def check_page_watches(force: bool = False) -> list[dict]:
    """Check page watches that are due. Returns the ones that fired:
    [{"url", "why"}]. The first check of a page only records it."""
    rules = _load_rules()
    fired = []
    now = time.time()
    for rule in rules:
        if rule.get("kind") != "page":
            continue
        if not force and now - rule.get("last_check", 0) < rule["every_minutes"] * 60:
            continue
        try:
            text = _page_text(rule["url"])
        except Exception:
            continue
        rule["last_check"] = now
        digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if rule.get("contains"):
            seen = rule["contains"].lower() in text.lower()
            if seen and not rule.get("seen"):
                fired.append({"url": rule["url"], "why": f"now mentions “{rule['contains']}”"})
            rule["seen"] = seen
        elif rule.get("last_hash") and digest != rule["last_hash"]:
            fired.append({"url": rule["url"], "why": "changed"})
        rule["last_hash"] = digest
    _save_rules(rules)
    return fired


# --------------------------------------------------------------- briefing
def daily_briefing() -> str:
    """Today in one message: open tasks, scheduled jobs, unread results,
    and how the PC is doing."""
    from vb.library.system import system_info
    lines = [time.strftime("%A %d %B")]
    try:
        from vb import config
        tasks = json.loads((config.HOME / "tasks.json").read_text("utf-8"))
        open_tasks = [t for t in tasks if not t.get("done")]
    except (OSError, ValueError):
        open_tasks = []
    lines.append(f"{len(open_tasks)} open tasks" + (":" if open_tasks else "."))
    lines += [f"  - {t.get('text', '')}" + (f" (due {t['due']})" if t.get("due") else "")
              for t in open_tasks[:8]]
    try:
        jobs = list_jobs()
        if jobs:
            lines.append(f"{len(jobs)} scheduled: " + ", ".join(j["name"] for j in jobs[:5]))
        waiting = inbox()
        if waiting:
            lines.append(f"{len(waiting)} results waiting in the inbox.")
    except Exception:
        pass
    info = system_info()
    lines.append(f"PC: {info['disk_free_gb']}GB free, RAM {info['ram_percent']}% used"
                 + (f", battery {info['battery_percent']}%" if info["battery_percent"] else ""))
    return "\n".join(lines)


PHRASES = {
    "schedule_request": ["every morning research the news", "run this every day at 9",
                         "do this every 3 hours"],
    "remind_me": ["remind me at 5pm to call mum", "remind me every day at 9 to stand up"],
    "list_jobs": ["what is scheduled", "list my scheduled jobs"],
    "cancel_job": ["cancel that reminder", "stop the scheduled job"],
    "inbox": ["what happened while i was away", "check my inbox results"],
    "add_folder_rule": ["move pdfs from downloads to documents automatically",
                        "whenever a photo lands in downloads put it in pictures"],
    "watch_page": ["tell me when this page changes", "watch this product page for a price drop",
                   "let me know when the site says in stock"],
    "list_rules": ["what rules have i set", "list my automations"],
    "remove_rule": ["delete that rule", "stop watching that page"],
    "apply_folder_rules": ["run my folder rules now"],
    "check_page_watches": ["check my watched pages now"],
    "daily_briefing": ["good morning", "brief me on today", "what is my day like"],
}

# "remind me to buy milk" stays a to-do (add_task); a time or a repeat makes
# it a notification at that moment.
TRIGGERS = {
    "remind_me": [r"\bremind me\b.*\b(at \d|every|each|daily|weekdays?|in \d+ (min|hour))",
                  r"\b(at \d{1,2}(:\d\d)?\s*(am|pm)?|every (day|morning|weekday))\b.*\bremind",
                  # A clock time on its own: "remind me … at 9:30" wants a ping then.
                  r"\bat \d{1,2}(:\d\d|\s*(am|pm))"],
    "watch_page": [r"\b(tell|let) me (know )?when\b.*\b(page|site|price|stock)\b"],
    "add_folder_rule": [r"\b(whenever|every time|automatically)\b.*\b(move|put|file)\b"],
}

DANGER = {"cancel_job", "remove_rule"}

_RULES = "os.environ['VB_RULES_FILE'] = os.path.join(TMP, 'rules.json')"
TESTS = {
    "schedule_request": {"call": "callable(schedule_request)", "expect": "result"},
    "remind_me": {"call": "callable(remind_me)", "expect": "result"},
    "list_jobs": {"call": "list_jobs()", "expect": "isinstance(result, list)"},
    "cancel_job": {"call": "cancel_job('vb-no-such-job-7f3a')", "expect": "result is False"},
    "inbox": {"call": "inbox()", "expect": "isinstance(result, list)"},
    "add_folder_rule": {"setup": _RULES,
                        "call": "(add_folder_rule(TMP, '*.pdf', os.path.join(TMP, 'pdfs')), list_rules())",
                        "expect": "len(result[1]) == 1 and result[1][0]['id'] == result[0]"},
    "apply_folder_rules": {"setup": _RULES + "\nos.makedirs(os.path.join(TMP, 'in'))\n"
                           "for n in ('a.pdf', 'b.txt'): open(os.path.join(TMP, 'in', n), 'w').write(n)\n"
                           "add_folder_rule(os.path.join(TMP, 'in'), '*.pdf', os.path.join(TMP, 'out'), 0)",
                           "call": "apply_folder_rules()",
                           "expect": "len(result) == 1 and result[0].endswith('a.pdf') and "
                                     "os.path.exists(os.path.join(TMP, 'in', 'b.txt'))"},
    "watch_page": {"setup": _RULES, "call": "(watch_page('https://example.com', 'Domain'), list_rules())",
                   "expect": "result[1][0]['kind'] == 'page' and result[1][0]['contains'] == 'Domain'"},
    "check_page_watches": {"setup": _RULES + "\npage = os.path.join(TMP, 'p.html')\n"
                           "open(page, 'w').write('out of stock')\n"
                           "watch_page(page, contains='in stock now')\ncheck_page_watches(force=True)\n"
                           "open(page, 'w').write('in stock now!')",
                           "call": "check_page_watches(force=True)",
                           "expect": "len(result) == 1 and 'in stock now' in result[0]['why']"},
    "list_rules": {"setup": _RULES, "call": "list_rules()", "expect": "result == []"},
    "remove_rule": {"setup": _RULES, "call": "remove_rule(add_folder_rule(TMP, '*', TMP))",
                    "expect": "result is True"},
    "daily_briefing": {"call": "daily_briefing()", "expect": "'PC:' in result"},
}
