"""Running code and shell commands, which is where the capability lives.

An agent that can write and run a script can do things nobody wrote a skill
for. That is most of the difference between a menu of features and something
that can be given a real task. It is also the part that can wreck a machine, so
this module is the whole safety story:

    deny     never runs, not even with a yes. Things with no undo and no
             legitimate reason to be in a chat request: formatting a disk,
             wiping shadow copies, turning off Defender, editing the boot
             record.
    confirm  runs only after the user agrees. Deletes and writes outside the
             workspace, installs, shutdowns, anything pushed to a remote.
    allow    runs unattended. Reads, computation, and anything inside the
             workspace, which the agent owns.

Be clear about what this is not. It is a policy check over the text of a
command, not a sandbox: the code runs as the user, with the user's permissions,
on the user's real filesystem. Patterns catch the destructive things a model
reaches for by accident, and they are written to survive the obvious dodges —
an aliased import, a method called off a different name — but a determined
attempt to hide an intent from a regex will succeed. The isolation that would
actually contain it is a separate account or a container, and neither is here.
What is here is a fast check on the common case, a confirmation prompt on the
irreversible one, and `audit.jsonl`, which records every run either way.

That is the trade the user asked for: maximum capability, with the genuinely
irreversible actions gated.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from vb import config, progress

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULT_TIMEOUT = 120
MAX_OUTPUT = 6000          # characters handed back to the model


def workspace() -> Path:
    """The agent's own folder. Scripts, downloads and scratch files land here."""
    return config.data_dir("workspace")


def base() -> Path:
    """Where relative paths, scripts and commands start: the working folder
    the user chose (`vb.session`), otherwise the agent's own workspace."""
    from vb import session
    chosen = session.chosen_cwd()
    return Path(chosen) if chosen else workspace()


def writable(path) -> bool:
    """May the agent write here without asking? Inside its own workspace, or
    inside the folder the user chose to work in — choosing "make a react app
    in C:/dev/shop" is the user saying yes to files appearing there. Deleting
    and shelling out are still asked about separately."""
    if inside_workspace(path):
        return True
    from vb import session
    chosen = session.chosen_cwd()
    if not chosen or not isinstance(path, (str, Path)) or not str(path).strip():
        return False
    try:
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = Path(chosen) / target
        return target.resolve().is_relative_to(Path(chosen).resolve())
    except (OSError, ValueError, TypeError):
        return False


def audit_path() -> Path:
    return config.data_dir() / "audit.jsonl"


def inside_workspace(path) -> bool:
    """Is this path really inside the agent's own folder?

    One helper, used by everything that asks, because the obvious version is
    wrong: `str(target).startswith(str(workspace()))` says yes to
    `…/workspaceEVIL/x.txt`, which is a different directory entirely. Resolving
    first also collapses `..`, so a traversal cannot walk out and back in.
    """
    if not isinstance(path, (str, Path)) or not str(path).strip():
        # An empty path resolves to the workspace itself and would answer yes,
        # which is the wrong answer to "may I write to nowhere in particular".
        return False
    try:
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = workspace() / target
        return target.resolve().is_relative_to(workspace().resolve())
    except (OSError, ValueError, TypeError):
        return False


# ------------------------------------------------------------- the classifier
# No undo, no plausible reason to be here. These are refused outright.
DENY = [
    (r"\bformat\s+[a-z]:", "formats a drive"),
    (r"\bdiskpart\b", "repartitions disks"),
    (r"\bbcdedit\b|\bbootrec\b", "edits the boot configuration"),
    (r"vssadmin\s+delete\s+shadows", "deletes the restore points"),
    (r"\bcipher\s+/w", "wipes free space irrecoverably"),
    (r"Set-MpPreference[^\n]*DisableRealtimeMonitoring\s*\$?true", "disables Defender"),
    (r"\bmpcmdrun\b[^\n]*-RemoveDefinitions", "disables Defender"),
    (r"reg(\.exe)?\s+delete\s+[\"']?HK(LM|EY_LOCAL_MACHINE)", "deletes machine registry keys"),
    (r"\brm\s+(-[a-z]*[rf][a-z]*\s+)+/(\s|$)", "deletes the filesystem root"),
    (r"(?i)remove-item[^\n]*\b[a-z]:\\?\s*-recurse", "deletes a whole drive"),
    (r"\bdel\s+/[sq]\b[^\n]*\b[a-z]:\\(windows|program files)", "deletes system files"),
    (r":\(\)\s*\{.*\|.*&.*\}\s*;?\s*:", "fork bomb"),
    (r"\bnetsh\s+advfirewall\s+set\s+\w+\s+state\s+off", "turns the firewall off"),
]

# Reversible only with effort, or reaches outside this machine. Ask first.
CONFIRM = [
    (r"\b(shutdown|restart-computer|stop-computer)\b", "shuts the computer down"),
    (r"\b(rmdir|rd)\s+/s|\bremove-item\b[^\n]*-recurse|\brm\s+-[a-z]*r", "deletes a folder tree"),
    # `del` as a shell verb takes something that looks like a file: a switch, a
    # path separator, a wildcard or an extension. The Python keyword takes a
    # variable name. Without the distinction, `del old_var` raised a dialog on
    # perfectly ordinary code — and a user asked to approve harmless things
    # learns to approve everything, which costs more than it saves.
    (r"\b(del|erase)\s+(?:/[a-z]+\s+)*[\"']?[^\s\"']*"
     r"(?:[\\/*?]|\.[A-Za-z0-9]{1,4}\b)", "deletes files"),
    (r"\b(remove-item|rm|unlink)\b", "deletes files"),
    # The same intent written in Python. These are anchored to the modules that
    # actually delete things, not to the method name alone. The looser version
    # matched `my_list.remove(x)`, `text.replace("a","b")` and `df.rename(...)`
    # — ordinary lines in almost every generated script — and asking the user
    # to approve those, with a wrong reason attached, is how consent becomes a
    # reflex. `rmtree(` stays unanchored because it is unambiguous and it is
    # how an aliased import shows up.
    (r"\brmtree\s*\(|\bos\.(remove|unlink|rmdir|removedirs)\s*\(|"
     r"\bsend2trash\b|\bPath\([^)]*\)\.unlink\s*\(", "deletes files"),
    (r"\b(os|shutil)\.(rename|replace|move|copytree)\s*\(",
     "moves or renames files"),
    (r"\bos\.system\s*\(|\bos\.popen\s*\(|\bsubprocess\.\w+\s*\(|"
     r"\bPopen\s*\(|\bcheck_output\s*\(", "shells out to another command"),
    # Dynamic execution defeats every pattern above by construction: the string
    # being run is not in the source. `compile` is required to be a bare call —
    # `re.compile(...)` is in half the scripts written here and is not this.
    (r"\bexec\s*\(|\beval\s*\(|(?<![\w.])compile\s*\(|\b__import__\s*\(",
     "builds and runs code at runtime"),
    (r"\bctypes\b|\bwinreg\b|\bpywin32\b|\bwin32api\b",
     "reaches into Windows internals"),
    (r"\bgit\s+(push|reset\s+--hard|clean\s+-[a-z]*f)", "rewrites or publishes a repo"),
    # System-wide installs ask. A project's own `npm install` does not: it only
    # fills that project's node_modules, and asking every time made building a
    # project a chore of clicking yes. Global (-g) installs still ask.
    (r"\b(pip|pip3|winget|choco|scoop|apt|apt-get)\s+(install|uninstall|remove)",
     "installs or removes software"),
    (r"\b(npm|pnpm|yarn)\s+(install|i|add|uninstall|remove)\b[^\n]*\s(-g|--global)\b",
     "installs software for the whole PC"),
    (r"\bcurl\b[^\n]*\|\s*(sh|bash|powershell)|\biwr\b[^\n]*\|\s*iex", "runs a script off the internet"),
    (r"\bschtasks\b|\bnew-scheduledtask\b|\bsc(\.exe)?\s+(create|delete|config)\b",
     "changes what runs on this machine"),
    (r"\bnet\s+user\b|\bnew-localuser\b", "changes user accounts"),
    (r"\btaskkill\b|\bstop-process\b|\bkill\b", "kills running processes"),
    (r"reg(\.exe)?\s+(add|delete)\b|\bset-itemproperty[^\n]*hk(lm|cu):", "edits the registry"),
    (r"\b(move-item|mv|move|rename-item|ren)\b", "moves or renames files"),
    (r"\b(smtplib|sendmail|send-mailmessage)\b", "sends mail"),
    (r"requests\.(post|put|delete|patch)|urlopen\([^)]*data=", "sends data somewhere"),
]

# Writes are fine in the agent's own folder and worth a question outside it.
# Python and shell are told apart: `>` is a redirect in a shell and a
# comparison — or the `-> str` of an annotation — in Python. Matching it in
# Python asked for approval on every function that declared a return type and
# mentioned a path, which is every tool the buddy writes for itself.
PY_WRITE_HINT = re.compile(
    r"\bopen\([^)]*['\"][wax]b?\+?['\"]|\bwrite_text\b|\bwrite_bytes\b|\bmkdir\b",
    re.I)
WRITE_HINT = re.compile(
    PY_WRITE_HINT.pattern + r"|>\s*\S|\bout-file\b|\bset-content\b|"
    r"\badd-content\b|\bnew-item\b", re.I)


@dataclass
class Verdict:
    action: str            # allow | confirm | deny
    reason: str = ""

    @property
    def blocked(self) -> bool:
        return self.action == "deny"


def classify(command: str, *, cwd: str | None = None,
             python: bool = False) -> Verdict:
    """Decide what this command is allowed to do, before running any of it."""
    text = command or ""
    for pattern, why in DENY:
        if re.search(pattern, text, re.I):
            return Verdict("deny", why)
    for pattern, why in CONFIRM:
        if re.search(pattern, text, re.I):
            return Verdict("confirm", why)
    hint = PY_WRITE_HINT if python else WRITE_HINT
    if hint.search(text) and not _writes_only_inside(text, cwd):
        return Verdict("confirm", "writes outside its own workspace")
    return Verdict("allow")


def _writes_only_inside(text: str, cwd: str | None) -> bool:
    """True when no absolute path outside the workspace is mentioned.

    Relative paths resolve against the workspace, so a command with no absolute
    path in it cannot escape. Anything naming a path elsewhere is treated as
    writing there, even if it is only reading it — over-asking is the cheap
    mistake here.
    """
    try:
        if cwd and not writable(cwd):
            return False
    except (OSError, ValueError):
        return False
    for hit in re.findall(r"[a-zA-Z]:[\\/][^\s\"'<>|]*|/[^\s\"'<>|:]{3,}", text):
        if not writable(hit.strip("\"'")):
            return False
    return True


# ---------------------------------------------------------------- approvals
# How much the user wants to be asked. A yes to every package.json edit while
# building a project teaches nothing except to click Yes without reading.
#   ask   — every confirm-level action asks (the default)
#   edits — writing, editing, moving and renaming anywhere go through; deleting,
#           installing, shelling out and the rest still ask
#   all   — nothing asks; DENY-level actions are still refused
APPROVAL_LEVELS = ("ask", "edits", "all")
_EDIT_REASON = re.compile(r"\bwrites\b|moves or renames|outside the working folder", re.I)


def is_edit_reason(reason: str) -> bool:
    return bool(_EDIT_REASON.search(reason or ""))


def auto_approved(reason: str) -> bool:
    """Does the user's approval setting already say yes to this?"""
    if not reason or reason.startswith("REFUSED"):
        return False
    level = config.get("approvals", "ask")
    if level == "all":
        return True
    if level == "edits" and is_edit_reason(reason):
        return True
    return reason in (config.get("always_allow") or [])


def always_allow(reason: str) -> None:
    """The dialog's "don't ask again": edits raise the level, anything else
    is remembered by its reason ("shells out to another command")."""
    if is_edit_reason(reason):
        if config.get("approvals", "ask") == "ask":
            config.set("approvals", "edits")
        return
    kept = list(config.get("always_allow") or [])
    if reason not in kept:
        config.set("always_allow", kept + [reason])


# -------------------------------------------------------------------- audit
def _log(kind: str, command: str, verdict: Verdict, code: int | None,
         seconds: float) -> None:
    row = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "kind": kind,
        "verdict": verdict.action,
        "reason": verdict.reason,
        "exit": code,
        "seconds": round(seconds, 2),
        "command": command[:2000],
    }
    try:
        with audit_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass          # never let logging be the thing that fails a run


# ------------------------------------------------------------------ running
@dataclass
class Run:
    ok: bool
    output: str
    exit_code: int | None = None
    verdict: Verdict | None = None
    seconds: float = 0.0

    @property
    def silent(self) -> bool:
        """Ran fine and told us nothing. Not the same as having worked."""
        return self.ok and not self.output.strip()

    def as_observation(self) -> str:
        """What the model is shown. Truncated from the middle: an error is
        usually at the end, and the command that caused it at the start."""
        if self.silent:
            # Exit code zero on a silent script is the easiest thing in this
            # whole system to mistake for success. It has to read as a warning,
            # or the model calls finish on the strength of nothing at all.
            return (f"[ran in {self.seconds:.1f}s but printed nothing]\n"
                    f"That tells you nothing about whether it worked. Print the "
                    f"result, or read back what you wrote, before you finish.")
        text = self.output.strip() or "(no output)"
        if len(text) > MAX_OUTPUT:
            head, tail = text[:MAX_OUTPUT // 2], text[-MAX_OUTPUT // 2:]
            cut = len(text) - MAX_OUTPUT
            text = f"{head}\n… [{cut} characters cut] …\n{tail}"
        status = "ok" if self.ok else f"failed (exit {self.exit_code})"
        return f"[{status} in {self.seconds:.1f}s]\n{text}"


def _run_bounded(argv: list[str], *, cwd: str, timeout: int, env: dict
                 ) -> subprocess.CompletedProcess:
    """`subprocess.run`, except that a timeout really ends it.

    `subprocess.run` kills only the process it started. A shell that started
    `npm run dev` leaves node running with the shell's output pipe still
    open, and `run` then waits on that pipe for ever: the agent froze on a
    dev server for ten minutes with no way back. Here the whole process tree
    goes (`taskkill /T`), and what is left of the output is read with a
    deadline of its own. Raises TimeoutExpired, with whatever was printed.
    """
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, cwd=cwd, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW, env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=NO_WINDOW)
        else:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


# Commands that start something which never exits on its own. Waiting on one
# is waiting for ever, so run_shell hands them to the background instead.
LONG_RUNNING = re.compile(
    r"\b(npm|pnpm|yarn)\s+(run\s+)?(dev|start|serve|watch)\b|\bvite(\s|$)(?!build)|"
    r"\bnext\s+dev\b|\bnodemon\b|\buvicorn\b(?!.*--help)|\bflask\s+run\b|"
    r"\bmanage\.py\s+runserver\b|\bhttp\.server\b|\bstreamlit\s+run\b|"
    r"\b(serve|live-server)\s", re.I)


def long_running(command: str) -> bool:
    return bool(LONG_RUNNING.search(command or ""))


def _finish(proc: subprocess.CompletedProcess) -> str:
    return ((proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")).strip()


def run_shell(command: str, *, cwd: str | None = None,
              timeout: int = DEFAULT_TIMEOUT, approved: bool = False) -> Run:
    """Run a shell command. PowerShell on Windows, sh elsewhere."""
    verdict = classify(command, cwd=cwd)
    if verdict.blocked or (verdict.action == "confirm" and not approved):
        _log("shell", command, verdict, None, 0.0)
        note = ("Refused: this " + verdict.reason + "."
                if verdict.blocked else
                "Needs your approval first: this " + verdict.reason + ".")
        return Run(ok=False, output=note, verdict=verdict)

    where = str(cwd or base())
    Path(where).mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        argv = ["/bin/sh", "-c", command]

    progress.say(f"Running: {command[:70]}")
    started = time.time()
    try:
        proc = _run_bounded(argv, cwd=where, timeout=timeout,
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except subprocess.TimeoutExpired as exc:
        took = time.time() - started
        _log("shell", command, verdict, None, took)
        partial = (exc.output or "") if isinstance(exc.output, str) else ""
        return Run(ok=False, output=f"Timed out after {timeout}s and was stopped "
                                    f"(with everything it started).\n{partial[-3000:]}",
                   verdict=verdict, seconds=took)
    except OSError as exc:
        took = time.time() - started
        _log("shell", command, verdict, None, took)
        return Run(ok=False, output=f"Could not start: {exc}", verdict=verdict,
                   seconds=took)
    took = time.time() - started
    _log("shell", command, verdict, proc.returncode, took)
    return Run(ok=proc.returncode == 0, output=_finish(proc),
               exit_code=proc.returncode, verdict=verdict, seconds=took)


def run_python(code: str, *, timeout: int = DEFAULT_TIMEOUT,
               approved: bool = False) -> Run:
    """Run a Python snippet in its own process, inside the workspace.

    A separate process, not exec() in ours: a script with an infinite loop or a
    segfault then costs a timeout instead of the whole app.
    """
    verdict = classify(code, python=True)
    if verdict.blocked or (verdict.action == "confirm" and not approved):
        _log("python", code, verdict, None, 0.0)
        note = ("Refused: this " + verdict.reason + "."
                if verdict.blocked else
                "Needs your approval first: this " + verdict.reason + ".")
        return Run(ok=False, output=note, verdict=verdict)

    # Scripts run in the working folder, so relative paths mean what the
    # user means; the script file itself still lives in the workspace.
    home = base()
    home.mkdir(parents=True, exist_ok=True)
    workspace().mkdir(parents=True, exist_ok=True)
    # Unique, not a timestamp: two scripts started in the same millisecond —
    # the forge testing blocks while the loop runs one — wrote over each
    # other, and each ran a mixture of both.
    import uuid
    script = workspace() / f"_step_{uuid.uuid4().hex[:12]}.py"
    try:
        script.write_text(code, "utf-8")
    except OSError as exc:
        return Run(ok=False, output=f"Could not write the script: {exc}",
                   verdict=verdict)

    progress.say("Running a script…")
    frozen = getattr(sys, "frozen", False)
    # `from vblib import ...` — the block library — from any script. Frozen,
    # the runner is the app's own interpreter and already has it.
    from vb import library
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "PYTHONPATH": os.pathsep.join(
               p for p in (library.pythonpath(), os.environ.get("PYTHONPATH", ""))
               if p)}
    sink = script.with_suffix(".out")
    argv = ([sys.executable, "--py", str(script), str(sink)] if frozen
            else [sys.executable, str(script)])
    started = time.time()
    try:
        proc = _run_bounded(argv, cwd=str(home), timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        took = time.time() - started
        _log("python", code, verdict, None, took)
        return Run(ok=False, output=f"Timed out after {timeout}s.",
                   verdict=verdict, seconds=took)
    finally:
        if frozen:
            try:
                captured = sink.read_text("utf-8", errors="replace")
            except OSError:
                captured = ""
        for leftover in (script, sink):
            try:
                leftover.unlink()
            except OSError:
                pass
    took = time.time() - started
    if frozen:
        proc.stdout, proc.stderr = captured, proc.stderr
    _log("python", code, verdict, proc.returncode, took)
    return Run(ok=proc.returncode == 0, output=_finish(proc),
               exit_code=proc.returncode, verdict=verdict, seconds=took)


def recent_audit(limit: int = 20) -> list[dict]:
    try:
        lines = audit_path().read_text("utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
