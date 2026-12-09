"""Everything the loop can actually do, described in a way a model can call.

Two sources feed one list. The skills already in `vb/skills/` become tools
automatically — their signature is the schema and their docstring is the
description, so writing a skill still means writing one function and nothing
else. On top of those sit the primitives a skill cannot cover: reading and
writing files, running a script, searching what it remembers, and saying it is
done.

The primitives are the important half. A fixed menu of skills can only do the
things somebody predicted; `run_python` can do the rest, which is why the tool
list stays short instead of growing to sixty entries.
"""
from __future__ import annotations

import os
import re

import inspect
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from vb import memory, sandbox
from vb.registry import Result, all_skills, load_all

MAX_READ = 20000
MAX_MENU = 6            # task-specific tools offered per request, before primitives
SCORE_FLOOR = 0.30      # below this the router is guessing, not matching
DANGER_FLOOR = 0.55     # irreversible skills need a clear match, not a near one

# "The user said yes to this one call." Thread-local, not a module flag: the
# panel runs a loop on a worker thread while the UI thread is still alive, and
# a permission granted in one run must never be visible to another. It is also
# cleared immediately after the call it was granted for.
_grant = threading.local()


def _approved(name: str) -> bool:
    return name in getattr(_grant, "names", ())


@dataclass
class Tool:
    name: str
    description: str
    params: dict                      # JSON schema properties
    required: list[str]
    run: Callable[..., Any]
    danger: bool = False              # always asks, whatever the mode
    tags: list[str] = field(default_factory=list)

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.params,
                    "required": self.required,
                },
            },
        }


# ------------------------------------------------------- skills become tools
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean",
               list: "array", dict: "object"}


def _param_schema(param: inspect.Parameter) -> dict:
    kind = _JSON_TYPES.get(param.annotation, "string")
    out: dict = {"type": kind}
    if param.default not in (inspect.Parameter.empty, None):
        out["description"] = f"defaults to {param.default!r}"
    return out


def _from_skill(skill) -> Tool | None:
    if skill.schema:
        return Tool(name=skill.name, description=skill.description,
                    params=dict(skill.schema.get("params") or {}),
                    required=list(skill.schema.get("required") or []),
                    run=lambda **kwargs: skill.run(**kwargs),
                    danger=skill.danger, tags=list(skill.tags))
    try:
        sig = inspect.signature(skill.run)
    except (TypeError, ValueError):
        return None
    props, required = {}, []
    for name, param in sig.parameters.items():
        if name.startswith("_") or param.kind in (param.VAR_POSITIONAL,
                                                  param.VAR_KEYWORD):
            continue
        props[name] = _param_schema(param)
        if param.default is inspect.Parameter.empty:
            required.append(name)

    def call(**kwargs):
        return skill.run(**kwargs)

    return Tool(name=skill.name, description=skill.description, params=props,
                required=required, run=call, danger=skill.danger,
                tags=list(skill.tags))


# -------------------------------------------------------------- primitives
def _where(path: str) -> Path:
    """A path the model gave: absolute as is, relative to the working folder."""
    target = Path(str(path or "").strip().strip('"')).expanduser()
    return target if target.is_absolute() else sandbox.base() / target


def _tool_read_file(path: str, max_chars: int = 4000, start_line: int = 0,
                    end_line: int = 0) -> Result:
    """Read a text file. For code, pass start_line/end_line to read just that
    part (lines are numbered in the output, so edit_file can quote them)."""
    target = _where(path)
    if not target.exists():
        return Result.fail(f"There is no file at {target}.")
    if target.is_dir():
        return Result.fail(f"{target} is a folder. Use list_dir.")
    try:
        text = target.read_text("utf-8", errors="replace")
    except OSError as exc:
        return Result.fail(f"Could not read {target}: {exc}")
    if start_line or end_line:
        lines = text.splitlines()
        lo = max(1, int(start_line or 1))
        hi = min(len(lines), int(end_line or len(lines)))
        body = "\n".join(f"{n:5} {lines[n - 1]}" for n in range(lo, hi + 1))
        return Result(text=f"{target} lines {lo}-{hi} of {len(lines)}\n{body}",
                      data={"path": str(target), "lines": len(lines)})
    cut = int(max_chars or 4000)
    clipped = text[:cut]
    note = "" if len(text) <= cut else f"\n… [{len(text) - cut} more characters]"
    return Result(text=clipped + note, data={"path": str(target), "size": len(text)})


def _tool_write_file(path: str, content: str) -> Result:
    """Write a text file, replacing what is there."""
    target = _where(path)
    if not sandbox.writable(target) and not _approved("write_file"):
        # Outside its own folder and the working folder the agent is editing
        # the user's things. The loop sets this flag only after a yes.
        return Result.fail(
            f"Writing to {target} is outside the working folder and needs approval.")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content or "", "utf-8")
    except OSError as exc:
        return Result.fail(f"Could not write {target}: {exc}")
    return Result(text=f"Wrote {len(content or '')} characters to {target}.")


def _tool_list_dir(path: str = "") -> Result:
    """List what is in a folder."""
    target = _where(path) if path else sandbox.base()
    if not target.is_dir():
        return Result.fail(f"{target} is not a folder.")
    try:
        entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError as exc:
        return Result.fail(f"Could not list {target}: {exc}")
    lines = [f"{'d' if p.is_dir() else '-'} {p.name}" for p in entries[:200]]
    more = "" if len(entries) <= 200 else f"\n… and {len(entries) - 200} more"
    return Result(text=f"{target}\n" + "\n".join(lines) + more)


PYTHON_HELP = """Write and run a Python script. Use this for anything the other
tools do not cover: counting, parsing, maths, bulk file work.

`code` is the whole script. Standard library only (os, pathlib, json, re);
the other tools are not Python functions here, but library blocks are:
`from vblib import list_files, read_text`. Real multi-line code, never
semicolon one-liners. Runs in the working folder. Only what you print comes
back, so print the answer."""

# What a broken script usually means, said in the terms the model can act on.
SYNTAX_HINT = ("\nHint: that is a syntax error. Rewrite it as proper multi-line "
               "Python — one statement per line, real indentation under `for` "
               "and `if` — rather than statements joined with semicolons.")
NAME_HINT = ("\nHint: that name does not exist in Python. The tools are not "
             "callable from inside a script; use the standard library "
             "(os, pathlib, re, json) to do it yourself.")
WRONG_DIR_HINT = ("\nHint: those are the scratch folder's own temporary files, "
                  "not the ones you were asked about. The script runs somewhere "
                  "else entirely, so os.getcwd() is useless here — put the full "
                  "path from the request into the script.")


def _tool_run_python(code: str) -> Result:
    from vb import executors
    run = executors.run_python(code, approved=_approved("run_python"))
    text = run.as_observation()
    # Searching the scratch folder and finding only its own step files is the
    # single most common wrong answer a small model produces here. It looks
    # like a successful run, so it has to be named as a mistake.
    if run.ok and "_step_" in text and ".virtualbuddy" in text:
        text += WRONG_DIR_HINT
    if not run.ok:
        # A failed script is the most common step in a run, so the observation
        # is worth more than the traceback alone. Naming the mistake is the
        # difference between the model fixing it and retrying it verbatim.
        if "SyntaxError" in text or "invalid syntax" in text:
            text += SYNTAX_HINT
        elif "NameError" in text:
            text += NAME_HINT
    return Result(ok=run.ok, text=text, data=run)


_tool_run_python.__doc__ = PYTHON_HELP


def _tool_run_shell(command: str) -> Result:
    """Run one shell command (PowerShell on Windows) and wait for it to
    finish. Dev servers and watchers are started in the background instead."""
    from vb import executors
    if sandbox.long_running(command):
        # It would never return: run it in the background and say so.
        started = _tool_run_background(command)
        started.text = ("That command keeps running (a server or watcher), so it "
                        "was started in the background — use check_background "
                        "to read its output.\n" + started.text)
        return started
    run = executors.run_shell(command, approved=_approved("run_shell"))
    return Result(ok=run.ok, text=run.as_observation(), data=run)


def _tool_edit_file(path: str, old: str, new: str) -> Result:
    """Change part of a file: replace the exact text `old` with `new`. `old`
    must appear exactly once — include a few surrounding lines to make it
    unique. Prefer this over write_file for changing existing code."""
    target = _where(path)
    if not target.is_file():
        return Result.fail(f"There is no file at {target}.")
    if not sandbox.writable(target) and not _approved("edit_file"):
        return Result.fail(f"Editing {target} is outside the working folder "
                           "and needs approval.")
    text = target.read_text("utf-8", errors="replace")
    count = text.count(old or "\0")
    if count != 1:
        return Result.fail(f"`old` appears {count} times in {target.name}; it must "
                           "appear exactly once. Read the file and quote more lines.")
    target.write_text(text.replace(old, new, 1), "utf-8")
    line = text[:text.index(old)].count("\n") + 1
    return Result(text=f"Edited {target} at line {line}.")


def _tool_search_code(pattern: str, path: str = "", glob: str = "*",
                      max_results: int = 60) -> Result:
    """Search files under a folder (the working folder by default) for a
    regular expression. Skips node_modules, .git, venvs and build output.
    Returns path:line: text for each match."""
    import fnmatch as _fn
    import re as _re
    root = _where(path) if path else sandbox.base()
    try:
        rx = _re.compile(pattern, _re.I)
    except _re.error as exc:
        return Result.fail(f"Bad pattern: {exc}")
    skip = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build",
            ".next", ".cache", "target"}
    hits = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        for name in files:
            if not _fn.fnmatch(name, glob):
                continue
            full = Path(folder) / name
            try:
                if full.stat().st_size > 2_000_000:
                    continue
                for n, line in enumerate(full.read_text("utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{full.relative_to(root)}:{n}: {line.strip()[:160]}")
                        if len(hits) >= max_results:
                            return Result(text="\n".join(hits) + "\n… (more matches)")
            except OSError:
                continue
    return Result(text="\n".join(hits) or f"No match for {pattern!r} under {root}.")


_background: dict[str, dict] = {}


def stop_background() -> int:
    """Stop every background job and what it started. Called when the app
    exits, so a dev server the agent started does not outlive the buddy."""
    import subprocess as _sp
    stopped = 0
    for job in _background.values():
        proc = job["proc"]
        if proc.poll() is None:
            if os.name == "nt":
                _sp.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        capture_output=True, creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
            else:
                proc.kill()
            stopped += 1
    return stopped


import atexit as _atexit  # noqa: E402
_atexit.register(stop_background)


def _tool_run_background(command: str, name: str = "") -> Result:
    """Start a long-running command (a dev server, a watch build) in the
    working folder without waiting for it. Use check_background to read its
    output. Use run_shell for commands that finish."""
    import subprocess as _sp
    import uuid as _uuid
    verdict = sandbox.classify(command, cwd=str(sandbox.base()))
    if verdict.blocked or (verdict.action == "confirm" and not _approved("run_background")):
        return Result.fail(f"Needs approval first: this {verdict.reason}.")
    key = name or _uuid.uuid4().hex[:6]
    log = sandbox.workspace() / f"bg_{key}.log"
    fh = open(log, "w", encoding="utf-8", errors="replace")
    argv = (["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
            if os.name == "nt" else ["/bin/sh", "-c", command])
    proc = _sp.Popen(argv, cwd=str(sandbox.base()), stdout=fh, stderr=_sp.STDOUT,
                     creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
    _background[key] = {"proc": proc, "log": log, "command": command}
    import time as _time
    _time.sleep(4)
    head = log.read_text("utf-8", errors="replace")[-1500:]
    state = "still running" if proc.poll() is None else f"exited ({proc.returncode})"
    return Result(text=f"Started {key!r} ({state}). First output:\n{head or '(none yet)'}")


def _tool_check_background(name: str = "", stop: bool = False) -> Result:
    """Read the latest output of a background command, or stop it."""
    if not _background:
        return Result(text="Nothing is running in the background.")
    key = name or list(_background)[-1]
    job = _background.get(key)
    if not job:
        return Result.fail(f"No background job {key!r}. Running: {', '.join(_background)}")
    if stop and job["proc"].poll() is None:
        job["proc"].terminate()
    tail = job["log"].read_text("utf-8", errors="replace")[-2500:]
    state = "running" if job["proc"].poll() is None else f"exited ({job['proc'].returncode})"
    return Result(text=f"{key} is {state}.\n{tail}")


def _tool_use_folder(path: str) -> Result:
    """Make a folder the working folder (it is created if needed). Do this
    first when the user names a folder or project to work in; later commands,
    scripts and relative paths then run there, and the choice is kept for the
    rest of the conversation."""
    from vb import session
    try:
        chosen = session.set_cwd(path)
    except OSError as exc:
        return Result.fail(f"Could not use {path}: {exc}")
    entries = sorted(Path(chosen).iterdir())[:30]
    listing = ", ".join(e.name + ("/" if e.is_dir() else "") for e in entries) or "empty"
    return Result(text=f"Working folder is now {chosen}. It contains: {listing}")


def _tool_remember(text: str) -> Result:
    """Store something worth knowing next time."""
    return Result(text="Noted." if memory.remember(text, "fact") else
                  "Already knew that.")


def _tool_recall(query: str) -> Result:
    """Look up what was remembered earlier."""
    notes = memory.recall(query, limit=6)
    if not notes:
        return Result(text="Nothing remembered about that.")
    return Result(text="\n".join(f"- {n.text} ({n.age()})" for n in notes))


def _tool_finish(answer: str) -> Result:
    """Give the user the final answer and stop. Call this when the task is
    done, or when you have established it cannot be."""
    return Result(text=answer or "")


def _tool_search_tools(query: str) -> Result:
    """Find more tools when none of the ones you have fits. Describe what you
    need to do ("resize images", "change the volume"); the matching tools
    become callable from your next step."""
    from vb import toolindex
    hits = toolindex.index().search(query, k=5)
    if not hits:
        return Result(ok=False, text="No tool matches that. Use run_python.")
    known = all_tools()
    lines = []
    for name, _score in hits:
        tool = known.get(name)
        if tool:
            args = ", ".join(tool.params) or "no arguments"
            lines.append(f"- {name}({args}): "
                         f"{tool.description.strip().splitlines()[0][:120]}")
    return Result(text="Now available:\n" + "\n".join(lines),
                  data=[name for name, _ in hits])


PRIMITIVES = [
    Tool("run_python", _tool_run_python.__doc__ or "",
         {"code": {"type": "string", "description": "the script to run"}},
         ["code"], _tool_run_python, tags=["exec"]),
    Tool("run_shell", _tool_run_shell.__doc__ or "",
         {"command": {"type": "string", "description": "the command"}},
         ["command"], _tool_run_shell, tags=["exec"]),
    Tool("read_file", _tool_read_file.__doc__ or "",
         {"path": {"type": "string"},
          "max_chars": {"type": "integer", "description": "defaults to 4000"},
          "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
         ["path"], _tool_read_file, tags=["files"]),
    Tool("write_file", _tool_write_file.__doc__ or "",
         {"path": {"type": "string"}, "content": {"type": "string"}},
         ["path", "content"], _tool_write_file, tags=["files"]),
    Tool("edit_file", _tool_edit_file.__doc__ or "",
         {"path": {"type": "string"}, "old": {"type": "string", "description": "exact text to replace"},
          "new": {"type": "string", "description": "what to put instead"}},
         ["path", "old", "new"], _tool_edit_file, tags=["files", "code"]),
    Tool("search_code", _tool_search_code.__doc__ or "",
         {"pattern": {"type": "string"}, "path": {"type": "string"},
          "glob": {"type": "string", "description": "file name filter, e.g. *.tsx"}},
         ["pattern"], _tool_search_code, tags=["files", "code"]),
    Tool("use_folder", _tool_use_folder.__doc__ or "",
         {"path": {"type": "string"}}, ["path"], _tool_use_folder, tags=["files"]),
    Tool("run_background", _tool_run_background.__doc__ or "",
         {"command": {"type": "string"}, "name": {"type": "string"}},
         ["command"], _tool_run_background, tags=["exec", "code"]),
    Tool("check_background", _tool_check_background.__doc__ or "",
         {"name": {"type": "string"}, "stop": {"type": "boolean"}},
         [], _tool_check_background, tags=["exec", "code"]),
    Tool("list_dir", _tool_list_dir.__doc__ or "",
         {"path": {"type": "string", "description": "defaults to the workspace"}},
         [], _tool_list_dir, tags=["files"]),
    Tool("remember", _tool_remember.__doc__ or "",
         {"text": {"type": "string"}}, ["text"], _tool_remember, tags=["memory"]),
    Tool("recall", _tool_recall.__doc__ or "",
         {"query": {"type": "string"}}, ["query"], _tool_recall, tags=["memory"]),
    Tool("finish", _tool_finish.__doc__ or "",
         {"answer": {"type": "string",
                     "description": "the complete answer for the user"}},
         ["answer"], _tool_finish, tags=["control"]),
    Tool("search_tools", _tool_search_tools.__doc__ or "",
         {"query": {"type": "string",
                    "description": "what you need a tool for"}},
         ["query"], _tool_search_tools, tags=["control"]),
]


PRIMITIVE_NAMES = {t.name for t in PRIMITIVES} | {"search_tools"}


# ------------------------------------------------------------------ the list
_cache: dict[str, Tool] | None = None
_shadowed: list[str] = []


def all_tools(refresh: bool = False) -> dict[str, Tool]:
    global _cache
    if _cache is not None and not refresh:
        return _cache
    load_all()
    built: dict[str, Tool] = {}
    for name, skill in all_skills().items():
        tool = _from_skill(skill)
        if tool:
            built[name] = tool
    # Primitives win a name clash, and the clash is real: there is a
    # `read_file` skill that finds a file by name, and a `read_file` primitive
    # that takes a path. The loop wants the path one, because by the time it
    # calls it, it has the path. The displaced skill is recorded rather than
    # vanishing silently.
    global _shadowed
    _shadowed = [t.name for t in PRIMITIVES if t.name in built]
    for tool in PRIMITIVES:
        built[tool.name] = tool
    for tool in _mcp_tools():
        built.setdefault(tool.name, tool)     # never displace a local tool
    _cache = built
    return built


def _mcp_tools() -> list[Tool]:
    """Tools borrowed from configured MCP servers.

    Prefixed with the server name, because two servers offering `search` is
    normal and a collision would silently route to whichever loaded second.
    Failures here are swallowed: a misconfigured server in someone's config
    must not be the reason the buddy has no tools at all.
    """
    from vb import mcp
    out = []
    try:
        found = mcp.discover()
    except Exception:
        return out
    for server, schema in found:
        params = schema.get("inputSchema") or {}
        name = f"{server.name}_{schema['name']}"

        def call(_server=server, _tool=schema["name"], **kwargs):
            ok, text = _server.call(_tool, kwargs)
            return Result(ok=ok, text=text)

        out.append(Tool(
            name=name,
            description=schema.get("description", "")[:400] or name,
            params=params.get("properties") or {},
            required=list(params.get("required") or []),
            run=call, tags=["mcp", server.name]))
    return out


def shadowed() -> list[str]:
    """Skills hidden by a primitive of the same name."""
    all_tools()
    return list(_shadowed)


def get(name: str) -> Tool | None:
    return all_tools().get(name)


_router_cache = None


def _router():
    """One Router, reused. Building it re-encodes every skill phrase, and
    doing that per request throws away the reason the router is cheap."""
    global _router_cache
    if _router_cache is None:
        from vb.router import Router
        _router_cache = Router()
    return _router_cache


MENU = 3                  # deferred tools offered up front; search_tools finds more
RELATIVE_FLOOR = 0.85     # of the best hit's score
CORE_PRIMITIVES = {"run_python", "run_shell", "read_file", "write_file", "edit_file",
                   "list_dir", "finish", "search_tools"}
_CODE_REQUEST = re.compile(
    r"\b(code|coding|codebase|app|project|repo|build|compile|unit tests?|npm|npx|pip|"
    r"git|dev server|script|bug|refactor|react|vite|flask|django|node|website|"
    r"deploy|scaffold)\b", re.I)
_MEMORY_REQUEST = re.compile(r"\b(remember|recall|forget|last time|earlier|you said)\b", re.I)


def relevant(request: str, top: int = MENU) -> list[str]:
    """The tools worth offering for this request: tool search.

    Every tool is deferred. `vb.toolindex` scores them all against the request
    — the router's n-grams and trigger bonuses blended with embeddings — and
    the best few are offered with the primitives. If none fits, the model
    calls `search_tools` and the loop loads what it finds.

    A short menu is the cheapest accuracy there is: handed every tool, a
    small model asked to count files reached for disk_hogs, then list_tasks,
    because they were there and sounded vaguely related.
    """
    # Every tool schema is resent on every turn. The code tools (search_code,
    # background processes, use_folder) and memory tools ride along only when
    # the request is about code or memory; search_tools can still find them.
    if _CODE_REQUEST.search(request):
        always = [t.name for t in PRIMITIVES]
    else:
        always = [t.name for t in PRIMITIVES if t.name in CORE_PRIMITIVES]
        if _MEMORY_REQUEST.search(request):
            always += ["remember", "recall"]
    try:
        from vb import toolindex
        hits = toolindex.index().search(request, k=top)
    except Exception:
        # Search failed: the primitives alone, never the whole catalogue.
        return always
    # A floor as well as a cap: the top five always exist, but a request
    # that matches nothing well should get the primitives, not five
    # confident-looking strangers — that is how "save a summary to a file"
    # was once offered `delete_file`. Irreversible tools need a clear match.
    known = all_tools()
    # And relative to the best hit: the runners-up of a clear winner are
    # mostly strangers ("which file is largest" pulled in update_yourself),
    # and each one is a schema resent on every turn.
    best = hits[0][1] if hits else 0.0
    picked = [name for name, score in hits if name in known and
              score >= max(best * RELATIVE_FLOOR,
                           DANGER_FLOOR if known[name].danger else SCORE_FLOOR)]
    return list(dict.fromkeys(picked + always))


def schemas(names: list[str] | None = None) -> list[dict]:
    tools = all_tools()
    chosen = [tools[n] for n in names if n in tools] if names else list(tools.values())
    return [t.schema() for t in chosen]


def catalogue(names: list[str] | None = None) -> str:
    """The tool list as text, for backends that cannot take a schema."""
    tools = all_tools()
    chosen = [tools[n] for n in names if n in tools] if names else list(tools.values())
    lines = []
    for t in sorted(chosen, key=lambda x: x.name):
        args = ", ".join(t.params) or "no arguments"
        flag = "  [asks first]" if t.danger else ""
        lines.append(f"- {t.name}({args}): {t.description.strip().splitlines()[0]}{flag}")
    return "\n".join(lines)


def set_approved(name: str, approved: bool) -> None:
    """Record that the user said yes to this one call, on this thread."""
    names = set(getattr(_grant, "names", ()))
    names.add(name) if approved else names.discard(name)
    _grant.names = names
