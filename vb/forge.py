"""Growing the block library from work that went well — with the user's yes.

After a run that worked, passed the critic and did real work (ran a script, or
took several steps), the work model is shown what the loop did and the blocks
that already exist, and asked for two things:

* **new blocks**: small general functions for the parts no existing block
  covers — `file_hash(path)`, not `hash_the_jpgs_on_my_desktop()`;
* **a recipe**: the whole task as one function that calls blocks, with the
  request's phrasings, so the same request next time runs directly.

Nothing is trusted on sight. Each new block comes with a test that runs in the
sandbox against temporary files only; a test that names a real path is refused
outright, because a generated test for `recycle_files` pointed at the user's
Desktop is exactly the accident this guards against. The recipe is re-run on
the original request and must reproduce the loop's answer — unless it moves or
deletes things, in which case running it again is not a test, it is a second
copy of the side effect, and the block tests have to carry it.

Then it **asks**. The proposal waits until the user says Save or Not now; only
Save writes to `~/.virtualbuddy/library/`, reloads the library server and
re-indexes. Not now writes nothing at all.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from vb import config, library, progress, sandbox

WORK_STEPS = {"run_python", "run_shell"}
_NAME = re.compile(r"^[a-z][a-z0-9_]{2,48}$")
_REAL_PATH = re.compile(r"[A-Za-z]:[\\/]|~[\\/]|Path\.home|expanduser|USERPROFILE",
                        re.I)
_listeners: list = []
_pending: dict[str, "Proposal"] = {}
_lock = threading.Lock()


@dataclass
class Proposal:
    request: str
    blocks: list[dict] = field(default_factory=list)   # name, area, code, test
    recipe: dict | None = None      # name, description, phrases, code, example_args
    reused: list[str] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    staging: Path | None = None
    created: float = field(default_factory=time.time)

    def names(self) -> list[str]:
        return [b["name"] for b in self.blocks]

    def summary(self) -> str:
        """The question put to the user, in a sentence or two."""
        parts = []
        if self.blocks:
            parts.append(f"{len(self.blocks)} new building block"
                         f"{'s' if len(self.blocks) != 1 else ''} "
                         f"({', '.join(self.names())})")
        if self.recipe:
            parts.append(f"a shortcut for this task ({self.recipe['name']})")
        made = " and ".join(parts)
        reuse = (f" It reuses {', '.join(self.reused[:4])}."
                 if self.reused else "")
        return f"I worked out {made}, tested them, and can keep them for " \
               f"next time.{reuse} Save them?"


# ------------------------------------------------------------- listeners
def on_proposal(fn) -> None:
    """The UI asks to be told when a proposal is ready to put to the user."""
    _listeners.append(fn)


def pending() -> list[Proposal]:
    with _lock:
        return list(_pending.values())


# -------------------------------------------------------------- proposing
FORGE_SYSTEM = """You grow a library of small, reusable Python functions
("blocks") from a task an agent just completed.

Rules for blocks:
- One job each, general: arguments for every path, name, number or pattern. A
  block must work for anyone's files, not just this request's.
- Return plain data (list, dict, number, str) — never a sentence.
- Standard library first; psutil, send2trash, pypdf, docx, openpyxl, pptx and
  PIL are available. Put imports inside the function.
- Never permanently delete: use send2trash. Never overwrite without being told.
- Do NOT write a block that an existing block already does. Reuse them.
- Each block has a test: "setup" (Python that creates whatever files it needs
  inside the folder TMP, which already exists), "call" (an expression calling
  the block, using only TMP paths), "expect" (a Python boolean expression
  about `result`). Never mention any real path in a test.

The recipe: the whole task as ONE function that calls blocks by bare name (no
imports — every block is already in scope) and returns a short human answer.
Give "phrases": 5-8 ways a user would ask for this task, general, no paths.
Give "example_args": the arguments for THIS request.

Reply with one JSON object only:
{"reuse": ["existing_block", ...],
 "blocks": [{"name": "snake_case", "area": "files|system|web|automation",
             "code": "def name(...) -> ...:\\n    \\"\\"\\"One-line summary.\\"\\"\\"\\n    ...",
             "test": {"setup": "...", "call": "name(...)", "expect": "..."}}],
 "recipe": {"name": "snake_case_task", "description": "...", "phrases": [...],
            "code": "def snake_case_task(...) -> str:\\n    ...",
            "example_args": {...}}}

"blocks" may be empty when existing blocks already cover everything. If the
task cannot be made reusable (a one-off judgement, pure conversation), reply
{"skip": "why"}."""


def worth_forging(outcome) -> bool:
    if not (outcome.ok and outcome.answer) or getattr(outcome, "rescued", False):
        return False
    if outcome.verdict is not None and not outcome.verdict.passed:
        return False
    if config.get("learn_skills", "auto") == "off":
        return False
    used = {s.tool for s in outcome.steps if s.ok}
    already = used & set(library.load())
    # A run that was one existing block or recipe has nothing new to teach.
    if len(outcome.steps) == 1 and already:
        return False
    return bool(used & WORK_STEPS) or len(outcome.steps) >= 2


def _catalogue(request: str) -> str:
    """The existing blocks most relevant to the request, as signatures."""
    blocks = library.load()
    names: list[str] = []
    try:
        from vb import toolindex
        names = [n for n, _ in toolindex.index().search(request, k=20)
                 if n in blocks]
    except Exception:
        pass
    names += [n for n in blocks if n not in names]
    return "\n".join(library.signature(blocks[n]) for n in names[:30])


REPAIRS = 1        # one chance to fix its own work, with the exact error


def propose(outcome) -> tuple[Proposal | None, str]:
    """Ask for blocks and a recipe, then test them. (proposal or None, why).

    When the reply does not parse or a test fails, the model gets the error
    and its own JSON back once. Generated code fails on small things — a
    missing import, an off-by-one in the test's expectation — and a single
    round with the traceback fixes most of them; giving up on the first one
    threw away work that was nearly right."""
    from vb import backends
    transcript = outcome.transcript(width=1500, output=800)
    messages = [{"role": "system", "content": FORGE_SYSTEM},
                {"role": "user", "content":
                 f"Request: {outcome.request}\n\nSteps the agent ran:\n{transcript}\n\n"
                 f"Final answer:\n{outcome.answer[:1200]}\n\n"
                 f"Existing blocks (reuse these, do not rewrite them):\n"
                 f"{_catalogue(outcome.request) or '(none yet)'}"}]
    why = ""
    for attempt in range(REPAIRS + 1):
        reply = backends.chat(messages, tier="work", timeout=150, max_tokens=4000)
        raw = reply.content if reply else ""
        proposal, why, retry = _build(raw, outcome)
        if proposal or not retry or attempt == REPAIRS:
            return proposal, why
        progress.say("Fixing what the test caught…")
        messages += [{"role": "assistant", "content": raw or "(no reply)"},
                     {"role": "user", "content":
                      f"That did not pass: {why}\nFix it and reply with the "
                      f"complete corrected JSON object only."}]
    return None, why


def _build(raw: str, outcome) -> tuple[Proposal | None, str, bool]:
    """Parse, check and test one reply. (proposal, why, worth a repair)."""
    spec = _json_object(raw or "")
    if not spec:
        return None, "The reply was not a JSON object.", True
    if spec.get("skip"):
        return None, f"Not reusable: {spec['skip']}", False

    existing = set(library.load())
    proposal = Proposal(request=outcome.request,
                        reused=[n for n in spec.get("reuse") or [] if n in existing])
    for block in spec.get("blocks") or []:
        problem = _check_block(block, existing | set(proposal.names()))
        if problem == "duplicate":
            continue                      # the existing one serves; not an error
        if problem:
            return None, problem, True
        proposal.blocks.append(block)
    recipe = spec.get("recipe")
    if recipe:
        problem = _check_code(recipe.get("name", ""), recipe.get("code", ""))
        if problem:
            return None, f"Recipe: {problem}", True
        if recipe["name"] in existing:
            recipe = None                 # this task already has a shortcut
    proposal.recipe = recipe
    if not proposal.blocks and not proposal.recipe:
        return None, "Nothing new: existing blocks already cover it.", False

    _stage(proposal)
    problem = _test(proposal, outcome)
    if problem:
        _discard_staging(proposal)
        return None, problem, True
    return proposal, proposal.summary(), False


def _check_code(name: str, code: str) -> str:
    if not _NAME.match(name or ""):
        return f"bad name {name!r}"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"{name} does not compile: {exc}"
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    if len(funcs) != 1 or funcs[0].name != name:
        return f"{name} must be exactly one function called {name}"
    if sandbox.classify(code, python=True).blocked:
        return f"{name} does something that is never allowed"
    return ""


def _check_block(block: dict, taken: set[str]) -> str:
    name = block.get("name", "")
    if name in taken:
        return "duplicate"
    # The same job under a different name ("count_py_files" vs
    # "count_python_files_in_folder") — the title-shape rule from learning.py,
    # which is what actually separated duplicates when body text did not.
    from vb import learning
    shape = learning._shape(name)
    if any(learning._shape(t) == shape for t in taken):
        return "duplicate"
    problem = _check_code(name, block.get("code", ""))
    if problem:
        return problem
    test = block.get("test") or {}
    if not test.get("call") or not test.get("expect"):
        return f"{name} came without a test"
    if _REAL_PATH.search(" ".join(str(test.get(k, "")) for k in
                                  ("setup", "call", "expect"))):
        return f"{name}'s test touches a real path; tests may only use TMP"
    if block.get("area") not in library.AREAS:
        block["area"] = "files"
    return ""


# ----------------------------------------------------------------- testing
def _stage(proposal: Proposal) -> None:
    """Write the candidates to a staging folder the library can load from."""
    folder = library.user_dir() / ".pending" / proposal.id
    folder.mkdir(parents=True, exist_ok=True)
    by_area: dict[str, list[str]] = {}
    for block in proposal.blocks:
        by_area.setdefault(block["area"], []).append(block["code"].strip())
    for area, codes in by_area.items():
        (folder / f"{area}.py").write_text("\n\n\n".join(codes) + "\n", "utf-8")
    if proposal.recipe:
        (folder / "recipes.py").write_text(proposal.recipe["code"].strip() + "\n",
                                           "utf-8")
    proposal.staging = folder


def _run(code: str, staging: Path, timeout: int = 90) -> tuple[bool, str]:
    """Run a test script with the staged blocks importable via vblib."""
    import os
    os.environ["VB_LIBRARY_PENDING"] = str(staging)
    try:
        done = sandbox.run_python(code, timeout=timeout)
    finally:
        os.environ.pop("VB_LIBRARY_PENDING", None)
    return done.ok, (done.output or "").strip()


def _test(proposal: Proposal, outcome) -> str:
    for block in proposal.blocks:
        progress.say(f"Testing {block['name']}…")
        t = block["test"]
        setup = "\n".join("    " + line for line in
                          (t.get("setup") or "pass").splitlines())
        script = (
            "import tempfile, os\n"
            "from vblib import *\n"
            "TMP = tempfile.mkdtemp(prefix='vbtest_')\n"
            "def _setup():\n"
            "    global TMP\n"
            f"{setup}\n"
            "_setup()\n"
            f"result = {t['call']}\n"
            f"assert ({t['expect']}), 'unexpected result: ' + repr(result)[:300]\n"
            "print('PASS')\n")
        ok, out = _run(script, proposal.staging)
        if not ok or "PASS" not in out:
            return f"{block['name']} failed its test: {out[-300:]}"
        block["test_passed"] = True
    recipe = proposal.recipe
    if recipe:
        source = recipe["code"]
        risky = sandbox.classify(source, python=True).action != "allow" or any(
            f"{n}(" in source for n in ("move_files", "recycle_files",
                                        "copy_files", "make_folder"))
        if risky:
            # Re-running a recipe that moves or deletes is not a test, it is
            # doing it twice. Its blocks were tested; it must at least load.
            ok, out = _run(f"from vblib import {recipe['name']}\nprint('PASS')",
                           proposal.staging)
            if not ok:
                return f"The recipe does not load: {out[-300:]}"
        else:
            progress.say(f"Checking {recipe['name']} gives the same answer…")
            args = json.dumps(recipe.get("example_args") or {})
            ok, out = _run(f"import json\nfrom vblib import {recipe['name']}\n"
                           f"print({recipe['name']}(**json.loads({args!r})))",
                           proposal.staging, timeout=120)
            if not ok:
                return f"The recipe failed on the original request: {out[-300:]}"
            if not _same_answer(outcome.request, outcome.answer, out):
                return "The recipe ran but did not match the loop's answer."
    return ""


def _same_answer(request: str, expected: str, got: str) -> bool:
    from vb import backends
    verdict = backends.ask_text(
        f"Question: {request}\n\nAnswer A:\n{expected[:1500]}\n\n"
        f"Answer B:\n{got[:1500]}\n\nDo A and B give the same facts (same "
        f"numbers, names, results)? Wording and formatting do not matter. "
        f"Reply with only YES or NO.",
        tier="fast", timeout=40, max_tokens=5)
    return bool(verdict) and verdict.strip().upper().startswith("Y")


# ------------------------------------------------------- saving or not
def save(proposal: Proposal) -> str:
    """Write the proposal into the user's library. Only on the user's yes."""
    folder = library.user_dir()
    meta = library.read_meta()
    for block in proposal.blocks:
        path = folder / f"{block['area']}.py"
        _append(path, block["code"])
        meta[block["name"]] = {"kind": "block", "area": block["area"],
                               "created": time.time(), "from": proposal.request[:200],
                               "test": block.get("test")}
    if proposal.recipe:
        r = proposal.recipe
        _append(folder / "recipes.py", r["code"])
        meta[r["name"]] = {"kind": "recipe", "created": time.time(),
                           "description": r.get("description", ""),
                           "phrases": list(dict.fromkeys(
                               [*(r.get("phrases") or []), proposal.request]))[:12],
                           "uses": 0, "fails": 0}
    library.write_meta(meta)
    _discard_staging(proposal)
    _refresh()
    saved = proposal.names() + ([proposal.recipe["name"]] if proposal.recipe else [])
    return "Saved " + ", ".join(saved) + "."


def discard(proposal: Proposal) -> None:
    _discard_staging(proposal)


def _append(path: Path, code: str) -> None:
    head = "" if path.exists() else (
        '"""Blocks VirtualBuddy wrote and you chose to keep. Edit or delete '
        'freely."""\n')
    existing = path.read_text("utf-8") if path.exists() else head
    path.write_text(existing.rstrip() + "\n\n\n" + code.strip() + "\n", "utf-8")


def _discard_staging(proposal: Proposal) -> None:
    with _lock:
        _pending.pop(proposal.id, None)
    if proposal.staging:
        shutil.rmtree(proposal.staging, ignore_errors=True)


def _refresh() -> None:
    library.invalidate()
    from vb import mcp
    mcp.reload("library")


def remove(name: str) -> bool:
    """Delete one user block or recipe from the shelf."""
    folder = library.user_dir()
    for path in folder.glob("*.py"):
        source = path.read_text("utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == name:
                lines = source.splitlines()
                del lines[node.lineno - 1 - len(node.decorator_list):node.end_lineno]
                path.write_text("\n".join(lines).rstrip() + "\n", "utf-8")
                meta = library.read_meta()
                meta.pop(name, None)
                library.write_meta(meta)
                _refresh()
                return True
    return False


def record_use(name: str, ok: bool) -> None:
    """Count a recipe's uses and failures; three failures more than uses and
    it is moved aside, out of the router's reach."""
    meta = library.read_meta()
    entry = meta.get(name)
    if not entry or entry.get("kind") != "recipe":
        return
    entry["uses" if ok else "fails"] = entry.get("uses" if ok else "fails", 0) + 1
    library.write_meta(meta)
    if entry.get("fails", 0) >= 3 and entry["fails"] > entry.get("uses", 0):
        remove(name)


# ------------------------------------------------------------ background
def forge_later(outcome) -> None:
    """Propose in the background, then hand the proposal to the UI. The
    answer is never kept waiting for this."""
    if not worth_forging(outcome):
        return

    def work():
        try:
            proposal, _why = propose(outcome)
        except Exception:
            return
        if not proposal:
            return
        with _lock:
            _pending[proposal.id] = proposal
        if not _listeners:
            return                       # nobody to ask: it waits in pending()
        for fn in list(_listeners):
            try:
                fn(proposal)
            except Exception:
                pass

    threading.Thread(target=work, daemon=True, name="forge").start()


def _json_object(text: str) -> dict | None:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1]):
        try:
            out = json.loads(candidate)
            if isinstance(out, dict):
                return out
        except json.JSONDecodeError:
            continue
    return None


# ------------------------------------------------------------- migration
def migrate_old_tools() -> int:
    """v0.10 saved whole tools to ~/.virtualbuddy/tools/<name>/ without
    asking. Those become recipes once, keeping their phrasings."""
    old = config.HOME / "tools"
    if not old.exists():
        return 0
    moved = 0
    meta = library.read_meta()
    recipes = library.user_dir() / "recipes.py"
    for folder in sorted(old.iterdir()):
        try:
            info = json.loads((folder / "tool.json").read_text("utf-8"))
            code = (folder / "tool.py").read_text("utf-8")
        except (OSError, json.JSONDecodeError):
            continue
        name = info.get("name") or folder.name
        if info.get("quarantined") or name in meta:
            continue
        renamed = re.sub(r"^def run\(", f"def {name}(", code, count=1, flags=re.M)
        if _check_code(name, renamed):
            continue
        _append(recipes, renamed)
        meta[name] = {"kind": "recipe", "created": info.get("created", time.time()),
                      "description": info.get("description", ""),
                      "phrases": info.get("phrases") or [], "uses": info.get("uses", 0),
                      "fails": info.get("fails", 0), "from": info.get("source", "")}
        moved += 1
    library.write_meta(meta)
    shutil.move(str(old), str(config.HOME / "tools.v010-migrated"))
    return moved
