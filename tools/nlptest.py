"""The free path: what is understood with no model at all.

Two parts, both deterministic (the model is stubbed out and every call to it
is counted, so a case that should be free and is not fails):

* parsing — steps, site searches, times, reminder text, arguments;
* routing — whole requests through `Agent.handle`, checking the skill (or
  plan of skills) chosen and that no model call was made.

    python tools/nlptest.py
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vb import backends, nlp  # noqa: E402

NOW = datetime(2026, 12, 9, 14, 0)
HOME = Path.home()

STEPS = [
    ("open youtube and search for 100 days of coding", ["search for 100 days of coding on youtube"]),
    ("open spotify and set volume to 30", ["open spotify", "set volume to 30"]),
    ("open notepad then remind me in 5 min to drink water",
     ["open notepad", "remind me in 5 min to drink water"]),
    ("find duplicate photos and videos in my pictures",
     ["find duplicate photos and videos in my pictures"]),
    ("open youtube, search for mrbeast and then set volume to 20",
     ["search for mrbeast on youtube", "set volume to 20"]),
    ("please open github and look up react hooks", ["search for react hooks on github"]),
    ("what is a mutex", ["what is a mutex"]),
]

SITES = [
    ("search for lofi beats on youtube", ("youtube", "lofi beats")),
    ("play lofi on spotify", ("spotify", "lofi")),
    ("youtube search python tutorial", ("youtube", "python tutorial")),
    ("search amazon for usb c cable", ("amazon", "usb c cable")),
    ("look up alan turing on wikipedia", ("wikipedia", "alan turing")),
    ("can you search for pizza near me on google maps", ("google maps", "pizza near me")),
    ("search for my resume", None),
    ("find invoices in downloads", None),
]

TIMES = [
    ("remind me in 10 minutes to stretch", "2026-12-09 14:10"),
    ("at 5pm call mom", "2026-12-09 17:00"),
    ("at 9 call mom", "2026-12-10 09:00"),
    ("tomorrow at 9 standup", "2026-12-10 09:00"),
    ("every weekday at 9 stand up", ""),
    ("what time is it", ""),
]

SMALLTALK = [("hi", True), ("hello buddy", True), ("thanks!", True),
             ("hi, open youtube", False), ("open youtube", False)]


def _args_cases():
    from vb.library.automation import remind_me
    from vb.library.files import find_duplicate_files, organize_by_type
    from vb.library.system import set_dark_mode, set_volume
    return [
        (set_volume, "set volume to 30", {"percent": 30}, True),
        (set_dark_mode, "turn on dark mode", {"on": True}, True),
        (set_dark_mode, "switch dark mode off", {"on": False}, True),
        (remind_me, "remind me in 10 minutes to stretch", {"text": "stretch"}, True),
        (remind_me, "remind me every day at 8am to take pills",
         {"text": "take pills", "daily": "08:00"}, True),
        (remind_me, "remind me to stretch", {"text": "stretch"}, False),
        (remind_me, "remind me every weekday at 9 to stand up", {}, False),
        (organize_by_type, "organise my downloads by type",
         {"folder": str(HOME / "Downloads")}, True),
        (find_duplicate_files, "find duplicates in C:/Users/sam/Pictures",
         {"folder": "C:/Users/sam/Pictures"}, True),
    ]


# Whole requests: (prompt, expected skills in order, or "loop"/"model").
ROUTES = [
    ("open youtube", ["open_site"]),
    ("open whatsapp", ["open_app"]),
    ("open youtube and search for 100 days of coding", ["search_site"]),
    ("search for lofi beats on youtube", ["search_site"]),
    ("play lofi on spotify", ["search_site"]),
    ("open spotify and set volume to 30", ["open_app", "set_volume"]),
    ("open notepad then remind me in 5 min to drink water", ["open_app", "remind_me"]),
    ("remind me in 10 minutes to stretch", ["remind_me"]),
    ("what's in my downloads", ["whats_in"]),
    ("what's using my cpu", ["running_apps"]),
    ("open calculator", ["open_app"]),
    ("go to github.com", ["open_site"]),
    ("search the web for tide times in goa", ["web_search"]),
    ("set volume to 40", ["set_volume"]),
    ("organise my downloads by type", ["organize_by_type"]),
    ("show my todo list", ["list_tasks"]),
    ("turn on dark mode", ["set_dark_mode"]),
    ("hi", "answer"),
    ("thanks", "answer"),
    ("make a flask hello app in Desktop/demo", "loop"),
]


class _Counter:
    calls = 0

    @classmethod
    def chat(cls, *a, **k):
        cls.calls += 1
        return backends.Reply(error="stubbed")


def check(label: str, got, want) -> bool:
    ok = got == want
    print(f"{'ok  ' if ok else 'FAIL'} {label:<58} -> {got!r}" + ("" if ok else f"   want {want!r}"))
    return ok


def main() -> int:
    passed = total = 0

    def tally(ok: bool):
        nonlocal passed, total
        total += 1
        passed += ok

    print("== steps")
    for text, want in STEPS:
        tally(check(text, nlp.steps(text), want))
    print("== site search")
    for text, want in SITES:
        tally(check(text, nlp.site_search(text), want))
    print("== times")
    for text, want in TIMES:
        tally(check(text, nlp.when(text, now=NOW), want))
    print("== smalltalk")
    for text, want in SMALLTALK:
        tally(check(text, nlp.smalltalk(text) is not None, want))
    print("== arguments")
    for fn, text, want, complete in _args_cases():
        args, done = nlp.quick_args(fn, text)
        shown = {k: v for k, v in args.items() if k in want}
        tally(check(f"{fn.__name__}: {text}", (shown, done), (want, complete)))

    print("== routing (model stubbed; must stay free)")
    backends.chat = _Counter.chat
    from vb import loop
    loop.available = lambda: (True, "")
    from vb.agent import Agent
    agent = Agent(persist=False)
    for prompt, want in ROUTES:
        before = _Counter.calls
        turn = agent.handle(prompt)
        if turn.task:
            got = "loop"
        elif turn.plan:
            got = [s.skill.name for s in turn.plan.steps]
        elif turn.pending:
            got = [turn.pending.skill.name]
        elif turn.result is not None:
            got = "answer"
        else:
            got = "?"
        free = _Counter.calls == before
        tally(check(prompt, (got, free), (want, True)))
        agent._history = []

    print(f"\n{passed}/{total} passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
