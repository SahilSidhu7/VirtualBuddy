"""The step/time limit asks before stopping (vb.loop.run's `extend`).

A stub model that never finishes: it lists the same folder forever. With a
3-step budget the loop must ask at step 3; "keep going" gives it 3 more and it
asks again at 6; "stop" ends it there, marked stopped so "continue" can
resume. With no `extend` it stops at 3, as before. A time limit asks the same
way. No network, no real model.

    python tools/limittest.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vb import backends, loop  # noqa: E402

calls = {"n": 0, "delay": 0.0}


def fake_chat(messages, tools=None, **_kw):
    calls["n"] += 1
    time.sleep(calls["delay"])
    return backends.Reply(tool_calls=[backends.ToolCall(
        name="list_dir", args={"path": str(Path(__file__).parent)}, id=f"c{calls['n']}")])


backends.chat = fake_chat
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok   " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))


def run(answers, **kw):
    asked = []

    def extend(steps, seconds):
        asked.append(steps)
        return answers.pop(0) if answers else False

    out = loop.run("count the files in this folder forever", allow_critic=False,
                   extend=extend if answers is not None else None,
                   _record_episode=False, **kw)
    return out, asked


out, asked = run(None, max_steps=3)
check("no extend: stops at the limit", out.stopped and len(out.steps) == 3,
      f"{len(out.steps)} steps, note={out.note!r}")

out, asked = run([False], max_steps=3)
check("asks at the limit", asked == [3], f"asked at {asked}")
check("'stop' stops and keeps the work", out.stopped and len(out.steps) == 3)

out, asked = run([True, False], max_steps=3)
check("'keep going' gives the same budget again", asked == [3, 6] and len(out.steps) == 6,
      f"asked at {asked}, {len(out.steps)} steps")

out, asked = run([True, True, False], max_steps=2)
check("can keep going more than once", asked == [2, 4, 6] and len(out.steps) == 6,
      f"asked at {asked}")

calls["delay"] = 0.2
out, asked = run([False], max_steps=50, deadline=time.time() + 1.0)
check("time limit asks too", len(asked) == 1 and out.stopped and "time" in out.note.lower(),
      f"asked {len(asked)}x, note={out.note!r}")

print(f"\n{'all passed' if not failures else f'{failures} failed'}")
raise SystemExit(1 if failures else 0)
