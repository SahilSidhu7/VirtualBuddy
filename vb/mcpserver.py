"""The other side of `vb.mcp`: VirtualBuddy's own capabilities as MCP servers.

The core (panel, router, loop, memory) stays small, and what the buddy can *do*
lives in servers under `vb/servers/`, each its own process. A server is a list
of ordinary skill modules — the same `@skill` functions as before — served
over stdio JSON-RPC. So a capability is written once and is equally usable by
the buddy, by Claude Desktop, by Cursor, or by anything else that speaks MCP.

No SDK. The protocol needed here is three methods, and one more dependency in
a frozen build is one more thing that breaks only on the user's machine.

Two additions on top of plain MCP, both in places the spec leaves open:

* Each tool's `_meta` carries what the router needs: phrases, trigger
  patterns, `danger`, `slow`. The core turns those back into a skill, so
  routing and approval work exactly as when the skill was in-process.
* A call may pass `_prompt` instead of arguments. The server then runs the
  skill's own slot extraction on it — argument parsing stays next to the
  function that takes the arguments, not duplicated in the core. With
  `_preview` too, it returns the extracted arguments without running.

Progress (`progress.say`) goes back as `notifications/message` with logger
"progress", which the client shows in the panel while the call runs.
"""
from __future__ import annotations

import importlib
import json
import sys
import threading
from typing import Any

from vb import progress
from vb.registry import Result, Skill

PROTOCOL = "2024-11-05"
_JSON_TYPES = {"str": "string", "int": "integer", "float": "number",
               "bool": "boolean", "list": "array", "dict": "object"}

_out_lock = threading.Lock()
_out = None


# -------------------------------------------------------------------- wire
def _streams():
    """stdin/stdout as text, even in the windowed (no console) build, where
    PyInstaller may leave `sys.stdout` as None while the pipe handles the
    client passed are perfectly usable."""
    import io
    import os
    stdin, stdout = sys.stdin, sys.stdout
    if stdin is None or stdout is None:
        import msvcrt
        import ctypes
        k32 = ctypes.windll.kernel32
        stdin = io.TextIOWrapper(os.fdopen(msvcrt.open_osfhandle(
            k32.GetStdHandle(-10), os.O_RDONLY), "rb"), encoding="utf-8")
        stdout = io.TextIOWrapper(os.fdopen(msvcrt.open_osfhandle(
            k32.GetStdHandle(-11), 0), "wb"), encoding="utf-8")
    else:
        stdin.reconfigure(encoding="utf-8")
        stdout.reconfigure(encoding="utf-8")
    return stdin, stdout


def _send(message: dict) -> None:
    with _out_lock:
        _out.write(json.dumps(message, ensure_ascii=False) + "\n")
        _out.flush()


def _say(text: str) -> None:
    _send({"jsonrpc": "2.0", "method": "notifications/message",
           "params": {"level": "info", "logger": "progress", "data": str(text)}})


# ------------------------------------------------------------------ schema
def _schema(skill: Skill) -> dict:
    """JSON schema for a skill's arguments, from its signature.

    Annotations arrive as strings (`from __future__ import annotations` is in
    every skill module), so they are matched by name — reading them as types
    made every argument a "string", including counts and flags.
    """
    import inspect
    if skill.schema:
        return {"type": "object", "properties": skill.schema.get("params") or {},
                "required": skill.schema.get("required") or []}
    props, required = {}, []
    try:
        params = inspect.signature(skill.run).parameters.items()
    except (TypeError, ValueError):
        params = []
    for name, p in params:
        if name.startswith("_") or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        annotation = p.annotation if isinstance(p.annotation, str) else \
            getattr(p.annotation, "__name__", "str")
        entry: dict[str, Any] = {"type": _JSON_TYPES.get(
            annotation.split("|")[0].strip(), "string")}
        if p.default is not inspect.Parameter.empty and p.default not in (None, ""):
            entry["description"] = f"defaults to {p.default!r}"
        props[name] = entry
        if p.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


def describe(skill: Skill) -> dict:
    return {
        "name": skill.name,
        "description": skill.description,
        "inputSchema": _schema(skill),
        "_meta": {"vb": {
            "phrases": skill.phrases, "triggers": skill.triggers,
            "requires": skill.requires, "broad": skill.broad,
            "danger": skill.danger, "slow": skill.slow, "tags": skill.tags,
        }},
    }


# ------------------------------------------------------------------- calls
def _call(skills: dict[str, Skill], name: str, args: dict) -> dict:
    skill = skills.get(name)
    if not skill:
        return {"content": [{"type": "text", "text": f"No tool called {name}."}],
                "isError": True}
    args = dict(args or {})
    prompt = args.pop("_prompt", None)
    preview = args.pop("_preview", False)
    if preview and prompt is not None and "library" in skill.tags:
        # Free first: arguments read by name and type need no model call,
        # and a complete set lets the core run the block without asking.
        try:
            from vb import nlp
            quick, complete = nlp.quick_args(getattr(skill.run, "__wrapped_fn__", None)
                                             or skill.run, prompt)
        except Exception:
            quick, complete = {}, False
        if complete:
            return {"content": [{"type": "text", "text": json.dumps(quick, default=str)}],
                    "_meta": {"vb": {"args": quick}}}
        # Library blocks read their arguments with a model call. The router
        # previews its top matches on every request, and paying a model call
        # per candidate just to draw a confirm card is not worth it: they
        # are read when the block actually runs.
        return {"content": [{"type": "text", "text": "{}"}],
                "_meta": {"vb": {"args": {"_prompt": prompt}}}}
    if prompt is not None and not args:
        args = {k: v for k, v in skill.extract(prompt).items() if v is not None}
    if preview:
        return {"content": [{"type": "text", "text": json.dumps(args, default=str)}],
                "_meta": {"vb": {"args": args}}}
    try:
        with progress.listening(_say):
            out = skill.run(**args)
    except TypeError as exc:
        out = Result.fail(f"{name} couldn't accept those arguments.", str(exc))
    except Exception as exc:
        out = Result.fail(f"{name} failed.", f"{type(exc).__name__}: {exc}")
    if not isinstance(out, Result):
        out = Result(text=str(out))
    return {"content": [{"type": "text", "text": out.text or ""}],
            "isError": not out.ok,
            "_meta": {"vb": {"ok": out.ok, "detail": out.detail}}}


def serve(name: str, modules: list[str]) -> int:
    """Import the skill modules, then answer JSON-RPC on stdio until EOF."""
    global _out
    from vb import registry
    before = set(registry.all_skills())
    for module in modules:
        importlib.import_module(module)
    skills = {k: v for k, v in registry.all_skills().items() if k not in before}

    stdin, _out = _streams()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            continue                                   # notifications
        params = msg.get("params") or {}
        if method == "initialize":
            from vb import __version__
            result = {"protocolVersion": PROTOCOL,
                      "capabilities": {"tools": {}, "logging": {}},
                      "serverInfo": {"name": f"vb-{name}", "version": __version__}}
        elif method == "tools/list":
            result = {"tools": [describe(s) for s in skills.values()]}
        elif method == "tools/call":
            result = _call(skills, params.get("name", ""),
                           params.get("arguments") or {})
        elif method == "ping":
            result = {}
        else:
            _send({"jsonrpc": "2.0", "id": mid,
                   "error": {"code": -32601, "message": f"no method {method}"}})
            continue
        _send({"jsonrpc": "2.0", "id": mid, "result": result})
    return 0
