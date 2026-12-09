"""How many tokens does a request cost? Real model, fixed prompts.

Two kinds of prompt:
* route — only `Agent.handle` runs (routing + deciding), nothing is executed,
  so commands like "open youtube" cost nothing but tokens to measure;
* task — read-only jobs that go through the whole loop (with every approval
  declined), to measure what a real multi-step run costs.

    python tools/tokenbench.py            # both
    python tools/tokenbench.py --route    # routing only (fast, cheap)
    python tools/tokenbench.py --runs 3   # repeat and average

Prints one line per prompt (path, model calls, tokens) and the totals,
including the share of route prompts that needed no model call at all.
Needs an API key; uses an in-memory conversation so no chat is touched.
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vb import usage  # noqa: E402
from vb.agent import Agent  # noqa: E402

ROUTE = [
    "open youtube",
    "open whatsapp",
    "open youtube and search for 100 days of coding",
    "search for lofi beats on youtube",
    "open spotify and set volume to 30",
    "remind me in 10 minutes to stretch",
    "weather in delhi",
    "what's in my downloads",
    "what's using my cpu",
    "open calculator",
    "go to github.com",
    "search the web for tide times in goa",
    "set volume to 40",
    "take a screenshot",
    "what is a mutex",
    "hi",
    "open notepad then remind me in 5 min to drink water",
    "find duplicate photos in my pictures",
    "make a flask hello app in Desktop/demo",
    "organise my downloads by type",
]

TASKS = [
    f"how many python files are in {ROOT / 'vb'} and which one is the largest",
    f"read {ROOT / 'README.md'} and tell me in two lines what this project is",
    "what's using the most memory on this pc right now, top 3",
]


def path_of(turn) -> str:
    if turn.task:
        return "loop"
    if turn.plan:
        return "plan[" + " → ".join(
            s.skill.name + "(" + ",".join(f"{k}={str(v)[:20]}" for k, v in s.args.items() if v) + ")"
            for s in turn.plan.steps) + "]"
    if turn.result is not None and turn.pending is None:
        return "answer: " + (turn.result.text or "")[:40].replace("\n", " ")
    if turn.matches:
        top = turn.matches[0]
        args = ",".join(f"{k}={str(v)[:24]}" for k, v in (top.slots or {}).items() if v)
        return f"{top.skill.name}({args})"
    return "answer" if turn.result else "?"


def bench_route(agent: Agent) -> list[dict]:
    rows = []
    for prompt in ROUTE:
        usage.begin()
        started = time.time()
        turn = agent.handle(prompt)
        r = usage.request()
        rows.append({"prompt": prompt, "path": path_of(turn), "calls": r["calls"],
                     "tokens": r["total"], "secs": time.time() - started})
        agent._history = []
    return rows


def bench_tasks(agent: Agent) -> list[dict]:
    rows = []
    for prompt in TASKS:
        usage.begin()
        started = time.time()
        turn = agent.handle(prompt)
        if turn.task or turn.matches:
            if not turn.task:
                turn.task = True
            agent.run_task(turn, approve=None)
        r = usage.request()
        ok = bool(turn.result and turn.result.ok)
        rows.append({"prompt": prompt[:60], "path": "loop", "calls": r["calls"],
                     "tokens": r["total"], "secs": time.time() - started, "ok": ok})
        agent._history = []
    return rows


def show(title: str, rows: list[dict]) -> None:
    print(f"\n== {title}")
    for r in rows:
        ok = "" if "ok" not in r else ("  ok" if r["ok"] else "  FAIL")
        print(f"{r['calls']:>3} calls {r['tokens']:>7} tok {r['secs']:>5.1f}s  "
              f"{r['prompt'][:52]:<52} → {r['path']}{ok}")
    total = sum(r["tokens"] for r in rows)
    free = sum(1 for r in rows if r["calls"] == 0)
    print(f"   total {total} tokens, mean {total / max(1, len(rows)):.0f}, "
          f"{free}/{len(rows)} with no model call")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--route", action="store_true", help="routing only")
    ap.add_argument("--tasks", action="store_true", help="loop tasks only")
    ap.add_argument("--runs", type=int, default=1)
    args = ap.parse_args()
    usage.CHAT = False
    agent = Agent(persist=False)
    totals = {"route": [], "tasks": []}
    for n in range(args.runs):
        if not args.tasks:
            rows = bench_route(agent)
            show(f"route run {n + 1}", rows)
            totals["route"].append(sum(r["tokens"] for r in rows))
        if not args.route:
            rows = bench_tasks(agent)
            show(f"tasks run {n + 1}", rows)
            totals["tasks"].append(sum(r["tokens"] for r in rows))
    for k, v in totals.items():
        if v:
            print(f"\n{k}: mean total {statistics.mean(v):.0f} tokens over {len(v)} run(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
