"""Tokens spent, counted where every model call passes (`provider.chat`).

Three totals: the current request (reset by `begin()` when a prompt arrives),
the open chat (stored in the chat file), and today (in `usage.json`, by date,
by tier). Embedding calls are not counted here; they are tiny and billed
separately.
"""
from __future__ import annotations

import json
import threading
import time

from vb import config

_lock = threading.Lock()
CHAT = True                   # add to the open chat's total (off in benchmarks)
_request = {"calls": 0, "prompt": 0, "completion": 0, "reasoning": 0}
_today: dict | None = None


def _path():
    return config.HOME / "usage.json"


def _load_today() -> dict:
    global _today
    day = time.strftime("%Y-%m-%d")
    if _today is None or _today.get("day") != day:
        try:
            data = json.loads(_path().read_text("utf-8"))
        except (OSError, ValueError):
            data = {}
        _today = data if data.get("day") == day else {"day": day, "tiers": {}}
    return _today


def begin() -> None:
    """A new request starts: its counter goes back to zero."""
    with _lock:
        for k in _request:
            _request[k] = 0


def record(tier: str, usage: dict | None) -> int:
    """Count one model call. Returns its total tokens."""
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("completion_tokens_details") or {}
    reasoning = int(details.get("reasoning_tokens") or 0)
    total = prompt + completion
    with _lock:
        _request["calls"] += 1
        _request["prompt"] += prompt
        _request["completion"] += completion
        _request["reasoning"] += reasoning
        today = _load_today()
        row = today["tiers"].setdefault(tier, {"calls": 0, "prompt": 0, "completion": 0})
        row["calls"] += 1
        row["prompt"] += prompt
        row["completion"] += completion
        try:
            config.HOME.mkdir(parents=True, exist_ok=True)
            _path().write_text(json.dumps(today), "utf-8")
        except OSError:
            pass
    if CHAT:
        try:
            from vb import session
            session.add_tokens(total)
        except Exception:
            pass
    return total


def request() -> dict:
    with _lock:
        return dict(_request, total=_request["prompt"] + _request["completion"])


def report() -> str:
    r = request()
    with _lock:
        today = _load_today()
    lines = [f"Last request: {r['calls']} model calls, {r['total']} tokens "
             f"({r['prompt']} in, {r['completion']} out)."]
    calls = sum(t["calls"] for t in today["tiers"].values())
    total = sum(t["prompt"] + t["completion"] for t in today["tiers"].values())
    lines.append(f"Today: {calls} calls, {total} tokens.")
    for tier, t in sorted(today["tiers"].items()):
        lines.append(f"  {tier}: {t['calls']} calls, {t['prompt']} in, "
                     f"{t['completion']} out")
    try:
        from vb import session
        lines.append(f"This chat: {session.current()['tokens']} tokens.")
    except Exception:
        pass
    return "\n".join(lines)
