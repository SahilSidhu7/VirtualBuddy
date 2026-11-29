"""Tools that live in someone else's process.

MCP is how the rest of the world ships agent tools now, and not speaking it
means every capability has to be written here by hand. A server is a program
that talks JSON-RPC over its own stdin and stdout; it advertises a list of
tools with JSON schemas, and those schemas are the same shape `vb.tools`
already uses. So an MCP tool becomes a `Tool` with no translation layer worth
the name.

Servers are configured in `config.json`:

    "mcp_servers": {
      "files": {"command": ["npx", "-y", "@modelcontextprotocol/server-filesystem",
                            "C:/Projects"]}
    }

Servers start the first time the tool list is built, not at boot — but be clear
that building the tool list *is* starting them, since a server has to be asked
what it offers. With none configured, which is the default, nothing launches at
all.

A server that fails is marked dead and not retried, and every read is bounded
by a queue fed from a reader thread rather than a bare `readline()`. That
matters more than it sounds: the usual way an stdio server fails is to sit
waiting on stdin having never written a byte, and a blocking read against that
never returns. One bad line in a config file would otherwise freeze the first
request the user makes, for good.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from vb import config

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
START_TIMEOUT = 25
CALL_TIMEOUT = 60
SLOW_TIMEOUT = 600          # research runs, full disk scans
PROTOCOL = "2024-11-05"


def _resolve(program: str) -> str:
    """The full path to an executable, for `Popen` without a shell.

    Windows-specific and not optional. Almost every published MCP server is
    launched with `npx`, and on Windows `npx` is `npx.cmd` — a batch file.
    `CreateProcess` does not consult PATHEXT, so `Popen(["npx", ...])` fails
    with `[WinError 2] The system cannot find the file specified` even though
    the command works perfectly in a terminal. Every Node-based server was
    unreachable because of it. `shutil.which` does apply PATHEXT, so resolving
    the name first is the whole fix — and `shell=True` is not used, because
    these arguments include user-supplied paths.
    """
    return shutil.which(program) or program


@dataclass
class Server:
    name: str
    command: list[str]
    env: dict = field(default_factory=dict)
    cwd: str | None = None
    builtin: bool = False         # one of VirtualBuddy's own servers
    _restarts: int = 0
    proc: subprocess.Popen | None = None
    tools: list[dict] = field(default_factory=list)
    error: str = ""
    _next_id: int = 1
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _lines: "queue.Queue" = field(default_factory=queue.Queue)
    _reader: threading.Thread | None = None
    _dead: bool = False           # start failed once; do not keep retrying

    # -- plumbing --------------------------------------------------------
    def _send(self, method: str, params: dict | None = None,
              notify: bool = False, timeout: float = CALL_TIMEOUT) -> dict | None:
        if not self.proc or not self.proc.stdin:
            return None
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            message["id"] = self._next_id
            self._next_id += 1
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.error = f"could not write to {self.name}: {exc}"
            return None
        return None if notify else self._read(message["id"], timeout)

    def _pump(self) -> None:
        """Read the server's output forever, onto a queue.

        A dedicated thread, because `readline()` blocks and cannot be given a
        timeout. Checking a deadline around a blocking read only works if the
        read returns, and the most common way an stdio server fails is by
        waiting silently on stdin — wrong arguments, missing config — at which
        point it never writes a byte and the caller waits for good.
        """
        stream = self.proc.stdout if self.proc else None
        if not stream:
            return
        try:
            for line in stream:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)             # end of stream

    def _read(self, want_id: int, timeout: float = CALL_TIMEOUT) -> dict | None:
        """Wait for the reply with this id, and give up when the clock runs out.

        Servers interleave notifications (logging, progress) with replies, so
        anything without our id is skipped rather than treated as the answer.
        """
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                self.error = f"{self.name} did not reply in {timeout}s"
                return None
            try:
                line = self._lines.get(timeout=left)
            except queue.Empty:
                self.error = f"{self.name} did not reply in {timeout}s"
                return None
            if line is None:
                self.error = f"{self.name} closed its output"
                return None
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue                      # servers print to stdout too
            if "id" not in message:
                _notification(message)
                continue
            if message.get("id") == want_id:
                if "error" in message:
                    self.error = str(message["error"])[:200]
                    return None
                return message.get("result") or {}

    # -- lifecycle -------------------------------------------------------
    def start(self) -> bool:
        if self.proc and self.proc.poll() is None:
            return True
        if self.proc and self._restarts < 1:
            # It was running and has died (a crash inside one tool). One
            # restart is worth it; a server that keeps dying is not.
            self._restarts += 1
            self.proc = None
        elif self._dead:
            # It failed once. Retrying on every tool listing turns one bad
            # config line into a stall on every request the user makes.
            return False
        try:
            self.proc = subprocess.Popen(
                [_resolve(self.command[0]), *self.command[1:]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                cwd=self.cwd,
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     **{k: str(v) for k, v in self.env.items()}})
        except (OSError, ValueError) as exc:
            self.error = f"{self.name} would not start: {exc}"
            self._dead = True
            return False

        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

        hello = self._send("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "VirtualBuddy", "version": _version()},
        }, timeout=START_TIMEOUT)
        if hello is None:
            self.stop()
            self._dead = True
            return False
        self._send("notifications/initialized", notify=True)

        listed = self._send("tools/list", timeout=START_TIMEOUT)
        if listed is None:
            self.stop()
            self._dead = True
            return False
        self.tools = [t for t in listed.get("tools", []) if t.get("name")]
        self.error = ""
        return True

    def stop(self) -> None:
        if not self.proc:
            return
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc = None

    def call(self, tool: str, args: dict) -> tuple[bool, str]:
        result = self.call_raw(tool, args)
        if result is None:
            return False, self.error or f"{self.name} did not answer."
        return True, _flatten(result)

    def call_raw(self, tool: str, args: dict, *, timeout: float = CALL_TIMEOUT,
                 wait: bool = True) -> dict | None:
        """The whole `tools/call` result, or None. `wait=False` gives up at
        once if another call is running on this server, rather than queueing
        behind a forty second research run."""
        if not self._lock.acquire(blocking=wait):
            return None
        try:
            if not self.start():
                return None
            return self._send("tools/call", {"name": tool, "arguments": args},
                              timeout=timeout)
        finally:
            self._lock.release()


def _flatten(result: dict) -> str:
    """MCP returns a list of content blocks. The loop wants text."""
    parts = []
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "resource":
            resource = block.get("resource") or {}
            parts.append(resource.get("text") or str(resource.get("uri", "")))
        else:
            parts.append(f"[{block.get('type', 'content')}]")
    text = "\n".join(p for p in parts if p).strip()
    if result.get("isError"):
        return f"The tool reported an error: {text or 'no detail given.'}"
    return text or "(the tool returned nothing)"


def _notification(message: dict) -> None:
    """A server's progress line, shown in the panel while its call runs.

    `_read` runs on the thread that made the call, so `progress.say` reaches
    whichever panel or terminal started the request."""
    params = message.get("params") or {}
    if message.get("method") == "notifications/message" \
            and params.get("logger") == "progress":
        from vb import progress
        progress.say(str(params.get("data", "")))


def _version() -> str:
    from vb import __version__
    return __version__


# ------------------------------------------------------------------ registry
_servers: dict[str, Server] = {}


def _builtin_command(name: str) -> tuple[list[str], str | None]:
    """How to launch one of our own servers: the app itself in the packaged
    build (there is no python.exe), `python -m vb.servers` from a checkout."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--mcp", name], None
    root = str(Path(__file__).resolve().parents[1])
    return [sys.executable, "-m", "vb.servers", name], root


def builtin() -> dict[str, Server]:
    """VirtualBuddy's own servers. Always present, never in the config."""
    from vb.servers import SERVERS
    for name in SERVERS:
        if name not in _servers:
            command, cwd = _builtin_command(name)
            _servers[name] = Server(name=name, command=command, cwd=cwd,
                                    builtin=True)
    return {n: s for n, s in _servers.items() if s.builtin}


def configured() -> dict[str, Server]:
    """Servers named in the config. Built lazily, never started here."""
    raw = config.get("mcp_servers") or {}
    if not isinstance(raw, dict):
        return {}
    from vb.servers import SERVERS
    for name, spec in raw.items():
        # A user server with our name would shadow one of ours.
        if name in _servers or name in SERVERS or not isinstance(spec, dict):
            continue
        command = spec.get("command")
        if isinstance(command, str):
            command = command.split()
        if not command:
            continue
        # `args` is a separate key in every MCP config in the wild — Claude
        # Desktop, Cursor and the servers' own READMEs all publish
        # {"command": "npx", "args": [...]}. It was being dropped here, so a
        # config copied from a server's documentation launched a bare `npx`,
        # which prints its help to stderr and then waits on stdin forever. The
        # symptom was "did not reply in 25s" — a hang, not a bad-config error,
        # which is why it read as a protocol problem.
        args = spec.get("args") or []
        if isinstance(args, str):
            args = args.split()
        _servers[name] = Server(name=name,
                                command=[*command, *(str(a) for a in args)],
                                env=dict(spec.get("env") or {}))
    return {n: s for n, s in _servers.items() if not s.builtin}


def discover() -> list[tuple[Server, dict]]:
    """Every tool the user's configured servers offer. Starts them to ask.

    Our own servers are not here: they become skills (`builtin_skills`)."""
    found = []
    for server in configured().values():
        if not server.start():
            continue
        for schema in server.tools:
            found.append((server, schema))
    return found


# ------------------------------------------------- our servers as skills
def _cache_path() -> Path:
    return config.data_dir() / "mcp_tools.json"


def _fingerprint(name: str) -> str:
    """Changes whenever the server's code could have: the app version, plus
    the modules' modification times when running from a checkout."""
    from vb.servers import SERVERS
    parts = [_version()]
    if name == "library":
        # The user's shelf changes at runtime, every time a block is saved.
        from vb import library
        for path in sorted(library.user_dir().glob("*.py")):
            parts.append(f"{path.name}:{int(path.stat().st_mtime_ns)}")
        # And the shipped blocks themselves: their phrases and triggers live
        # in vb/library/*.py, not in the server module, so editing them was
        # invisible to a key built from the server's own file.
        if not getattr(sys, "frozen", False):
            for path in sorted(Path(library.__file__).parent.glob("*.py")):
                parts.append(f"{path.name}:{int(path.stat().st_mtime_ns)}")
    if not getattr(sys, "frozen", False):
        import importlib.util
        for module in SERVERS.get(name, []):
            spec = importlib.util.find_spec(module)
            if spec and spec.origin:
                parts.append(str(int(os.path.getmtime(spec.origin))))
    return "-".join(parts)


def builtin_tools(name: str) -> list[dict]:
    """A built-in server's tool list, from the cache when it is current.

    The router needs every tool's phrases the moment the app opens, and
    starting four processes to ask would put that on the startup path. The
    list only changes when the code does, so it is asked once and kept."""
    try:
        cache = json.loads(_cache_path().read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        cache = {}
    entry = cache.get(name) or {}
    if entry.get("fingerprint") == _fingerprint(name) and entry.get("tools"):
        return entry["tools"]
    server = builtin()[name]
    with server._lock:
        started = server.start()
    if not started:
        return entry.get("tools") or []
    try:
        cache = json.loads(_cache_path().read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        cache = {}
    cache[name] = {"fingerprint": _fingerprint(name), "tools": server.tools}
    try:
        _cache_path().write_text(json.dumps(cache), "utf-8")
    except OSError:
        pass
    return server.tools


def _skill_for(server: Server, schema: dict):
    from vb.registry import Result, Skill
    meta = (schema.get("_meta") or {}).get("vb") or {}
    tool = schema["name"]
    slow = bool(meta.get("slow"))

    def run(**kwargs):
        result = server.call_raw(tool, kwargs,
                                 timeout=SLOW_TIMEOUT if slow else CALL_TIMEOUT)
        if result is None:
            return Result.fail(f"{tool} did not answer.", server.error or "")
        info = (result.get("_meta") or {}).get("vb") or {}
        text = "\n".join(b.get("text", "") for b in result.get("content") or []
                         if isinstance(b, dict) and b.get("type") == "text")
        return Result(ok=not result.get("isError"), text=text,
                      detail=info.get("detail") or "")

    def slots(text):
        result = server.call_raw(tool, {"_prompt": text, "_preview": True},
                                 timeout=10, wait=False)
        args = ((result or {}).get("_meta") or {}).get("vb", {}).get("args")
        return args if isinstance(args, dict) else {"_prompt": text}

    params = schema.get("inputSchema") or {}
    return Skill(
        name=tool, description=schema.get("description", ""),
        phrases=list(meta.get("phrases") or []), run=run, slots=slots,
        danger=bool(meta.get("danger")), slow=slow,
        tags=list(meta.get("tags") or []) + ["mcp", server.name],
        triggers=list(meta.get("triggers") or []),
        requires=list(meta.get("requires") or []),
        broad=bool(meta.get("broad")),
        schema={"params": params.get("properties") or {},
                "required": list(params.get("required") or [])})


def builtin_skills() -> list:
    """Every tool of every built-in server, as a skill in the core's registry.

    The router, the auto/confirm logic and danger approval keep working as if
    the skill were in-process; only `run` crosses to the server. Argument
    parsing stays in the server: the skill's own slot extraction runs there on
    the request text (`_prompt`), and `_preview` returns what it extracted so
    the panel can show "find_file(query='resume')" before running it."""
    from concurrent.futures import ThreadPoolExecutor
    servers = builtin()
    with ThreadPoolExecutor(max_workers=max(1, len(servers))) as pool:
        listed = dict(zip(servers, pool.map(builtin_tools, servers)))
    return [_skill_for(server, schema)
            for name, server in servers.items() for schema in listed[name]]


_listeners: list = []


def on_change(fn) -> None:
    """Called after a server's tools change, so routers can rebuild."""
    _listeners.append(fn)


def reload(name: str) -> int:
    """Restart one built-in server and swap its tools in the registry.

    Used after a block is saved: the library server re-reads the shelf, the
    stand-in skills are replaced, and the router and tool index see the new
    block without restarting the app. Returns the tool count."""
    from vb import registry, tools
    server = builtin()[name]
    with server._lock:
        server.stop()
        server._dead, server._restarts = False, 0
    registry_skills = registry.all_skills()
    for key in [k for k, sk in registry_skills.items()
                if "mcp" in sk.tags and name in sk.tags]:
        registry_skills.pop(key, None)
    fresh = [_skill_for(server, schema) for schema in builtin_tools(name)]
    for skill in fresh:
        registry_skills.setdefault(skill.name, skill)
    tools.all_tools(refresh=True)
    tools._router_cache = None
    for fn in list(_listeners):
        try:
            fn()
        except Exception:
            pass
    return len(fresh)


def warm() -> None:
    """Start our servers in the background, so the first call is not the one
    that pays for a process start."""
    def go():
        for server in builtin().values():
            try:
                with server._lock:
                    server.start()
            except Exception:
                pass
    threading.Thread(target=go, daemon=True, name="mcp-warm").start()


def shutdown() -> None:
    for server in _servers.values():
        server.stop()


def status() -> str:
    servers = {**builtin(), **configured()}
    if not servers:
        return ("No MCP servers configured. Add them under \"mcp_servers\" in "
                f"{config.CONFIG_PATH}.")
    lines = []
    for server in servers.values():
        if server.proc and server.proc.poll() is None:
            lines.append(f"  {server.name}: {len(server.tools)} tools, running")
        elif server.error:
            lines.append(f"  {server.name}: {server.error}")
        else:
            lines.append(f"  {server.name}: configured, not started")
    return "\n".join(lines)
