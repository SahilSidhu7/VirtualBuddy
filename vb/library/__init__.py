"""The block library: small universal functions the buddy composes.

A block is one plain function with typed arguments, a docstring and nothing
hard-coded — `list_files(folder, pattern="*", ...)`, `file_hash(path)`,
`set_volume(percent)`. Tasks are not written as one big script each; they are
short compositions of blocks, so the code for "hash a file" is written once
and reused by "find duplicates", "verify a backup" and whatever comes next.

Two shelves, same format:

    vb/library/<area>.py              shipped with the app
    ~/.virtualbuddy/library/<area>.py  written by the buddy, kept only after
                                       the user said yes (`vb.forge`)

`recipes.py` in the user shelf holds saved compositions: a whole task as one
function that calls blocks.

User modules are executed with every block already in their globals, so a
recipe calls `list_files(...)` directly, with no import. That avoids the
circular import a recipe doing `from vblib import x` would cause while vblib
itself is still loading them.

Inside `run_python`, scripts get the whole shelf with `from vblib import ...`.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
from typing import Callable

AREAS = ("files", "system", "web", "automation")
_cache: dict | None = None


def user_dir() -> Path:
    from vb import config
    return config.data_dir("library")


def meta_path() -> Path:
    return user_dir() / "meta.json"


def read_meta() -> dict:
    try:
        return json.loads(meta_path().read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_meta(meta: dict) -> None:
    meta_path().write_text(json.dumps(meta, indent=2), "utf-8")


def _public(module_globals: dict, origin: str) -> dict[str, Callable]:
    """The functions a module defines itself (not ones it imported)."""
    out = {}
    for name, obj in module_globals.items():
        if name.startswith("_") or not inspect.isfunction(obj):
            continue
        if getattr(obj, "__module__", None) == origin:
            out[name] = obj
    return out


def _stdlib() -> dict:
    """The modules generated code reaches for without importing them. A
    recipe that says `os.path.basename` and dies of NameError on its first
    run is a test failure about nothing."""
    import collections
    import datetime
    import glob
    import math
    import re
    import shutil
    import time as time_
    return {"os": os, "re": re, "json": json, "Path": Path, "shutil": shutil,
            "time": time_, "datetime": datetime, "math": math, "glob": glob,
            "collections": collections, "defaultdict": collections.defaultdict,
            "Counter": collections.Counter}


def _exec_user(path: Path, scope: dict, extra_dirs=()) -> dict[str, Callable]:
    """Run one user module with every block so far in its globals."""
    name = f"vblib_user_{path.stem}_{abs(hash(str(path.parent)))}"
    module_globals = {**_stdlib(), **scope, "__name__": name, "__file__": str(path)}
    code = path.read_text("utf-8")
    exec(compile(code, str(path), "exec"), module_globals)
    return _public(module_globals, name)


def load(refresh: bool = False, pending: Path | None = None) -> dict[str, Callable]:
    """Every block, shipped first then the user's, then recipes.

    `pending` is a staging folder of not-yet-approved blocks, loaded last so
    the forge can test them against the real library before asking.
    """
    global _cache
    if _cache is not None and not refresh and pending is None:
        return _cache
    blocks: dict[str, Callable] = {}
    for area in AREAS:
        try:
            module = importlib.import_module(f"vb.library.{area}")
        except ImportError:
            continue
        blocks.update(_public(vars(module), module.__name__))
    folders = [user_dir()] + ([pending] if pending else [])
    for folder in folders:
        for area in (*AREAS, "recipes"):
            path = folder / f"{area}.py"
            if path.exists():
                try:
                    blocks.update(_exec_user(path, dict(blocks)))
                except Exception as exc:          # a bad user file must not
                    blocks.setdefault(            # take the whole shelf down
                        f"_broken_{area}", lambda e=exc: str(e))
    blocks = {k: v for k, v in blocks.items() if not k.startswith("_broken_")}
    if pending is None:
        _cache = blocks
    return blocks


def kind(name: str) -> str:
    """"recipe" for a saved whole task, "block" for a building block."""
    fn = load().get(name)
    path = getattr(fn, "__code__", None)
    return "recipe" if path and path.co_filename.endswith("recipes.py") else "block"


def signature(fn: Callable) -> str:
    """`list_files(folder: str, pattern: str = '*') -> list` — one line."""
    try:
        sig = str(inspect.signature(fn)).replace("'", "")
    except (TypeError, ValueError):
        sig = "(...)"
    doc = (inspect.getdoc(fn) or "").splitlines()
    return f"{fn.__name__}{sig}" + (f"  — {doc[0]}" if doc else "")


def phrases(name: str) -> list[str]:
    """How a user might ask for this block. Shipped modules declare them in a
    module-level PHRASES dict; user blocks keep them in meta.json."""
    meta = read_meta().get(name) or {}
    if meta.get("phrases"):
        return list(meta["phrases"])
    for area in AREAS:
        try:
            module = importlib.import_module(f"vb.library.{area}")
        except ImportError:
            continue
        found = getattr(module, "PHRASES", {}).get(name)
        if found:
            return list(found)
    return []


def triggers(name: str) -> list[str]:
    """Giveaway patterns for a shipped block (module-level TRIGGERS), the
    same bounded router bonus the built-in skills get. "remind me … at 9"
    is a notification, "remind me to …" is a to-do, and only a word like
    "at" or "every" tells them apart."""
    for area in AREAS:
        try:
            module = importlib.import_module(f"vb.library.{area}")
        except ImportError:
            continue
        found = getattr(module, "TRIGGERS", {}).get(name)
        if found:
            return list(found)
    return []


def area_of(fn: Callable) -> str:
    module = getattr(fn, "__module__", "") or ""
    for area in AREAS:
        if module.endswith(f".{area}") or f"_user_{area}_" in module:
            return area
    return "recipes" if "_user_recipes_" in module else "files"


def pythonpath() -> str:
    """What `run_python` adds to PYTHONPATH so `import vblib` works."""
    return str(Path(__file__).resolve().parents[2])


def test_script(test: dict) -> str:
    """A block test as a script: `setup` makes files under TMP, `call` runs
    the block, `expect` is a boolean about `result`. Prints PASS."""
    setup = "\n".join("    " + line for line in
                      (test.get("setup") or "pass").splitlines())
    return ("import tempfile, os\n"
            f"{test.get('imports') or ''}\n"
            "from vblib import *\n"
            "TMP = tempfile.mkdtemp(prefix='vbtest_')\n"
            # A test's side records (the undo log) stay in its own folder.
            "os.environ['VB_UNDO_LOG'] = os.path.join(TMP, '.undo.json')\n"
            "def _setup():\n"
            "    global TMP\n"
            f"{setup}\n"
            "_setup()\n"
            f"result = {test['call']}\n"
            f"assert ({test['expect']}), 'unexpected result: ' + repr(result)[:300]\n"
            "print('PASS')\n")


def run_test(test: dict, pending: Path | None = None,
             timeout: int = 90) -> tuple[bool, str]:
    """Run one block test in the sandbox. (passed, output)."""
    from vb import sandbox
    if pending:
        os.environ["VB_LIBRARY_PENDING"] = str(pending)
    try:
        done = sandbox.run_python(test_script(test), timeout=timeout)
    finally:
        os.environ.pop("VB_LIBRARY_PENDING", None)
    out = (done.output or "").strip()
    return done.ok and "PASS" in out, out


def shipped_tests() -> dict[str, dict]:
    """Every shipped block's test, from each area module's TESTS dict."""
    tests = {}
    for area in AREAS:
        try:
            module = importlib.import_module(f"vb.library.{area}")
        except ImportError:
            continue
        for name, test in getattr(module, "TESTS", {}).items():
            tests[name] = {**test, "area": area}
    return tests


def shipped_danger(name: str) -> bool | None:
    """True/False for a shipped block (its module's DANGER set says), None
    for a user block — those are judged by the sandbox classifier instead.

    Shipped blocks are code written and reviewed here, and the classifier
    flags every `subprocess` call: `wifi_status` reading `netsh` would ask
    permission every time, and a user asked to approve harmless things learns
    to approve everything."""
    for area in AREAS:
        try:
            module = importlib.import_module(f"vb.library.{area}")
        except ImportError:
            continue
        if name in _public(vars(module), module.__name__):
            return name in getattr(module, "DANGER", set())
    return None


def invalidate() -> None:
    global _cache
    _cache = None
    os.environ.pop("VB_LIBRARY_PENDING", None)
