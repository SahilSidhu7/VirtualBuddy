"""The conversation, kept until the user asks for a new one.

Three things live here and survive a restart, in `~/.virtualbuddy/session.json`:

* **the conversation** — every exchange, not the last six. When it grows long
  the oldest turns are folded into a running summary by the fast model, so a
  follow-up an hour later still knows what "the project" is without the
  prompt growing without bound;
* **the working folder** — "create a react app in C:/dev/shop" makes that the
  folder later requests run in, until another one is chosen. Without one the
  buddy works across the whole PC from the user's home folder;
* **an unfinished task** — when a long job runs out of steps or time, what it
  had done so far is kept, and "continue" picks it up from there instead of
  starting over.

"New session" clears all three.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from vb import config

KEEP_MESSAGES = 40            # verbatim; older ones are summarised
SUMMARY_CHARS = 2500
ANSWER_CHARS = 1500           # per remembered answer
_lock = threading.Lock()
_state: dict | None = None


def _path() -> Path:
    return config.HOME / "session.json"


def _load() -> dict:
    global _state
    if _state is None:
        try:
            _state = json.loads(_path().read_text("utf-8"))
        except (OSError, ValueError):
            _state = {}
        _state.setdefault("messages", [])
        _state.setdefault("summary", "")
        _state.setdefault("cwd", "")
        _state.setdefault("unfinished", None)
        _state.setdefault("started", time.time())
    return _state


def _save() -> None:
    try:
        config.HOME.mkdir(parents=True, exist_ok=True)
        tmp = _path().with_suffix(".tmp")
        tmp.write_text(json.dumps(_load(), indent=1), "utf-8")
        os.replace(tmp, _path())
    except OSError:
        pass


# ----------------------------------------------------------- conversation
def history() -> list[dict]:
    """The prior turns to put in front of a request: a summary of the old
    part, if there is one, then the recent exchanges verbatim."""
    state = _load()
    out = []
    if state["summary"]:
        out.append({"role": "user", "content": "Summary of our conversation so far: "
                                               + state["summary"]})
        out.append({"role": "assistant", "content": "Understood."})
    return out + list(state["messages"])


def remember(prompt: str, answer: str) -> None:
    """Add one finished exchange."""
    if not (answer or "").strip():
        return
    with _lock:
        state = _load()
        state["messages"] += [{"role": "user", "content": prompt},
                              {"role": "assistant",
                               "content": " ".join(answer.split())[:ANSWER_CHARS]}]
        overflow = len(state["messages"]) - KEEP_MESSAGES
        if overflow > 0:
            old = state["messages"][:overflow + overflow % 2]
            state["messages"] = state["messages"][len(old):]
            state["summary"] = _fold(state["summary"], old)
        _save()


def _fold(summary: str, old: list[dict]) -> str:
    """Fold the oldest turns into the running summary. Falls back to keeping
    the requests themselves if the model is not reachable."""
    text = "\n".join(f"{m['role']}: {m['content'][:600]}" for m in old)
    try:
        from vb import backends
        folded = backends.ask_text(
            f"Summary so far:\n{summary or '(none)'}\n\nNew turns:\n{text}\n\n"
            "Rewrite the summary to include the new turns. Keep facts the user "
            "may refer back to: folders, project names, files made, decisions, "
            "preferences. Under 250 words, plain prose.",
            tier="fast", timeout=40, max_tokens=500)
    except Exception:
        folded = None
    if not folded:
        asked = "; ".join(m["content"][:120] for m in old if m["role"] == "user")
        folded = (summary + " Earlier the user asked: " + asked).strip()
    return folded[-SUMMARY_CHARS:]


def new() -> None:
    """Start a fresh session: conversation, working folder, unfinished task."""
    global _state
    with _lock:
        _state = {"messages": [], "summary": "", "cwd": "", "unfinished": None,
                  "started": time.time()}
        _save()


def turns() -> int:
    state = _load()
    return len(state["messages"]) // 2 + (1 if state["summary"] else 0)


# ---------------------------------------------------------- working folder
def cwd() -> str:
    """The folder requests run in: the one the user chose, else home."""
    chosen = _load().get("cwd") or ""
    if chosen and Path(chosen).is_dir():
        return chosen
    return str(Path.home())


def chosen_cwd() -> str:
    """Only a folder the user picked ('' when none). Writing inside it is
    allowed without asking; the home-folder default is not such a folder."""
    chosen = _load().get("cwd") or ""
    return chosen if chosen and Path(chosen).is_dir() else ""


def set_cwd(path: str) -> str:
    """Make a folder the working folder, creating it if needed."""
    target = Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
    if not target.is_absolute():
        target = Path(cwd()) / target
    target.mkdir(parents=True, exist_ok=True)
    with _lock:
        _load()["cwd"] = str(target.resolve())
        _save()
    return _load()["cwd"]


def clear_cwd() -> None:
    """Back to working across the whole PC."""
    with _lock:
        _load()["cwd"] = ""
        _save()


# ---------------------------------------------------------- unfinished task
def park(task: dict | None) -> None:
    """Keep (or clear) the state of a task that ran out of budget."""
    with _lock:
        _load()["unfinished"] = task
        _save()


def unfinished() -> dict | None:
    return _load().get("unfinished")
