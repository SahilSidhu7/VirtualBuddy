"""Chats: every conversation is kept, and you can switch between them.

Each chat is one file, `~/.virtualbuddy/chats/<id>.json`, holding:

* **the conversation** — every exchange in full (answers are clipped only when
  they are sent to the model, never on disk). When the model-facing part
  grows long the oldest turns are folded into a running summary by the fast
  model, so a follow-up an hour later still knows what "the project" is;
* **the working folder** — per chat. "create a react app in C:/dev/shop" makes
  that the folder later requests in this chat run in;
* **an unfinished task** — "continue" picks it up from where it stopped;
* **tokens spent** in the chat.

`chats/index.json` remembers which chat is open. "New chat" starts another
one; nothing is deleted unless the user deletes it. The functions below keep
the signatures the old single-session module had, and act on the open chat.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from vb import config

KEEP_MESSAGES = 40            # model-facing window; older ones are summarised
SUMMARY_CHARS = 2500
ANSWER_CHARS = 1500           # per answer, when sent to the model
TITLE_CHARS = 40
_lock = threading.RLock()
_state: dict | None = None    # the open chat


def _dir() -> Path:
    return config.HOME / "chats"


def _index_path() -> Path:
    return _dir() / "index.json"


def _chat_path(cid: str) -> Path:
    return _dir() / f"{cid}.json"


def _write(path: Path, data) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), "utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read(path: Path):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _blank(cid: str | None = None) -> dict:
    now = time.time()
    return {"id": cid or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
            "title": "", "created": now, "updated": now,
            "messages": [], "folded": 0, "summary": "", "cwd": "",
            "unfinished": None, "tokens": 0}


def _fill(state: dict) -> dict:
    for key, value in _blank(state.get("id")).items():
        state.setdefault(key, value)
    return state


def _migrate() -> dict | None:
    """The old single session.json becomes the first chat."""
    old = config.HOME / "session.json"
    data = _read(old)
    if not isinstance(data, dict) or not data.get("messages"):
        return None
    chat = _blank()
    chat.update({k: data.get(k) for k in ("messages", "summary", "cwd", "unfinished")
                 if data.get(k) is not None})
    chat["created"] = data.get("started") or chat["created"]
    first = next((m["content"] for m in chat["messages"] if m["role"] == "user"), "")
    chat["title"] = _title(first)
    _write(_chat_path(chat["id"]), chat)
    try:
        old.rename(old.with_suffix(".migrated"))
    except OSError:
        pass
    return chat


def _load() -> dict:
    global _state
    with _lock:
        if _state is None:
            index = _read(_index_path()) or {}
            chat = _read(_chat_path(index["active"])) if index.get("active") else None
            if not isinstance(chat, dict):
                chat = _migrate() or _blank()
            _state = _fill(chat)
            _write(_index_path(), {"active": _state["id"]})
        return _state


def _save() -> None:
    state = _load()
    if not state["messages"] and not state["cwd"]:
        return                  # an empty chat is not worth a file yet
    state["updated"] = time.time()
    _write(_chat_path(state["id"]), state)
    _write(_index_path(), {"active": state["id"]})


def _title(text: str) -> str:
    text = " ".join((text or "").split())
    return (text[:TITLE_CHARS - 1] + "…") if len(text) > TITLE_CHARS else text


# ----------------------------------------------------------- conversation
def history() -> list[dict]:
    """The prior turns to put in front of a request: a summary of the old
    part, if there is one, then the recent exchanges, answers clipped."""
    state = _load()
    out = []
    if state["summary"]:
        out.append({"role": "user", "content": "Summary of our conversation so far: "
                                               + state["summary"]})
        out.append({"role": "assistant", "content": "Understood."})
    for m in state["messages"][state["folded"]:]:
        text = m["content"]
        if m["role"] == "assistant":
            text = " ".join(text.split())[:ANSWER_CHARS]
        out.append({"role": m["role"], "content": text})
    return out


def messages() -> list[dict]:
    """Every exchange in the open chat, in full, for showing on screen."""
    return list(_load()["messages"])


def remember(prompt: str, answer: str, steps: list[str] | None = None,
             tokens: int = 0) -> None:
    """Add one finished exchange."""
    if not (answer or "").strip():
        return
    with _lock:
        state = _load()
        if not state["title"]:
            state["title"] = _title(prompt)
        reply = {"role": "assistant", "content": answer, "at": time.time()}
        if steps:
            reply["steps"] = list(steps)[-60:]
        if tokens:
            reply["tokens"] = tokens
        state["messages"] += [{"role": "user", "content": prompt, "at": time.time()},
                              reply]
        overflow = len(state["messages"]) - state["folded"] - KEEP_MESSAGES
        if overflow > 0:
            overflow += overflow % 2
            old = state["messages"][state["folded"]:state["folded"] + overflow]
            state["folded"] += len(old)
            state["summary"] = _fold(state["summary"], old)
        _save()


def add_tokens(n: int) -> None:
    if n:
        with _lock:
            _load()["tokens"] += int(n)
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


def turns() -> int:
    state = _load()
    return len(state["messages"]) // 2


# ------------------------------------------------------------------ chats
def new() -> str:
    """Open a fresh chat. The old one is kept. The working folder carries
    over, since a new chat about the same project is the common case."""
    global _state
    with _lock:
        folder = _load().get("cwd", "")
        _save()
        _state = _blank()
        _state["cwd"] = folder
        _write(_index_path(), {"active": _state["id"]})
        return _state["id"]


def current() -> dict:
    state = _load()
    return {"id": state["id"], "title": state["title"] or "New chat",
            "cwd": state["cwd"], "tokens": state["tokens"],
            "turns": len(state["messages"]) // 2}


def list_chats(query: str = "") -> list[dict]:
    """Every saved chat, newest first. `query` filters by title or text."""
    _save()
    out = []
    needle = query.lower().strip()
    for path in _dir().glob("*.json"):
        if path.name == "index.json":
            continue
        chat = _read(path)
        if not isinstance(chat, dict) or not chat.get("messages"):
            continue
        if needle and needle not in (chat.get("title") or "").lower() and not any(
                needle in m.get("content", "").lower() for m in chat["messages"]):
            continue
        out.append({"id": chat.get("id", path.stem), "title": chat.get("title") or "Untitled",
                    "updated": chat.get("updated", 0), "turns": len(chat["messages"]) // 2,
                    "cwd": chat.get("cwd", "")})
    return sorted(out, key=lambda c: c["updated"], reverse=True)


def switch(cid: str) -> bool:
    global _state
    chat = _read(_chat_path(cid))
    if not isinstance(chat, dict):
        return False
    with _lock:
        _save()
        _state = _fill(chat)
        _write(_index_path(), {"active": cid})
    return True


def rename(cid: str, title: str) -> None:
    with _lock:
        if _load()["id"] == cid:
            _load()["title"] = _title(title)
            _save()
            return
        chat = _read(_chat_path(cid))
        if isinstance(chat, dict):
            chat["title"] = _title(title)
            _write(_chat_path(cid), chat)


def delete(cid: str) -> None:
    """Remove a chat file. Deleting the open chat opens a fresh one."""
    with _lock:
        try:
            _chat_path(cid).unlink()
        except OSError:
            pass
        if _load()["id"] == cid:
            global _state
            _state = _blank()
            _write(_index_path(), {"active": _state["id"]})


def export(cid: str | None = None) -> str:
    """The chat as Markdown."""
    chat = _load() if not cid or cid == _load()["id"] else _read(_chat_path(cid))
    if not isinstance(chat, dict):
        return ""
    lines = [f"# {chat.get('title') or 'Chat'}", ""]
    if chat.get("cwd"):
        lines += [f"Working folder: `{chat['cwd']}`", ""]
    for m in chat["messages"]:
        who = "**You**" if m["role"] == "user" else "**Buddy**"
        lines += [f"{who}: {m['content']}", ""]
    return "\n".join(lines)


def safe_name(title: str) -> str:
    return re.sub(r"[^\w\- ]+", "", title).strip()[:60] or "chat"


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
