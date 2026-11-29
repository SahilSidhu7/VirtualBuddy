"""Run every shipped block's test, plus any the user has saved.

    python tools/tasktest.py               everything
    python tools/tasktest.py files         one area
    python tools/tasktest.py --ci          skip tests marked local_only

Each test runs in the sandbox exactly as the forge runs a new block's test:
`setup` builds files under a fresh temporary folder, `call` runs the block,
`expect` checks the result. Nothing touches real files. A test marked
`local_only` needs a desktop, a network or hardware (volume, Wi-Fi, a
browser), so CI skips it and a person runs it on a real machine.

Also checks every shipped block has a test, so a block cannot be added
untested without this failing.
"""
from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vb import library  # noqa: E402


def main(argv: list[str]) -> int:
    ci = "--ci" in argv
    areas = [a for a in argv if not a.startswith("-")]
    tests = library.shipped_tests()
    meta = library.read_meta()
    for name, entry in meta.items():
        if entry.get("kind") == "block" and entry.get("test"):
            tests.setdefault(name, {**entry["test"], "area": f"yours/{entry.get('area')}"})
    if areas:
        tests = {n: t for n, t in tests.items()
                 if any(t["area"].endswith(a) for a in areas)}

    # Coverage: a shipped block with no test is a failure, not a warning.
    import importlib
    untested = []
    for area in library.AREAS:
        if areas and area not in areas:
            continue
        module = importlib.import_module(f"vb.library.{area}")
        fns = library._public(vars(module), module.__name__)
        untested += [f"{area}.{n}" for n in fns if n not in getattr(module, "TESTS", {})]

    skipped = {n for n, t in tests.items() if ci and t.get("local_only")}
    run = {n: t for n, t in tests.items() if n not in skipped}
    started = time.time()
    # Browser tests one at a time: six browsers starting at once on a busy
    # machine missed their startup deadline, which tests the machine, not us.
    serial = {n: t for n, t in run.items() if t["area"].endswith("web")}
    parallel = {n: t for n, t in run.items() if n not in serial}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(parallel, pool.map(lambda t: library.run_test(t, timeout=120),
                                               parallel.values())))
    for name, test in serial.items():
        results[name] = library.run_test(test, timeout=120)
    failed = []
    for name in sorted(run, key=lambda n: (run[n]["area"], n)):
        ok, out = results[name]
        print(f"{'ok  ' if ok else 'FAIL'} {run[name]['area']:12} {name}")
        if not ok:
            failed.append((name, out))
    for name in sorted(skipped):
        print(f"skip {tests[name]['area']:12} {name}  (local only)")
    print(f"\n{len(run) - len(failed)}/{len(run)} passed"
          + (f", {len(skipped)} skipped" if skipped else "")
          + f" in {time.time() - started:.1f}s")
    for name, out in failed:
        print(f"\n--- {name}\n{out[-600:]}")
    for name in untested:
        print(f"UNTESTED {name}: add it to TESTS")
    return 1 if failed or untested else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
