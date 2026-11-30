"""The decider's handling of model replies, with the model stubbed out.

The live model is not deterministic and needs a key, so this checks what is
ours: how a reply is parsed and guarded. Each case is a canned reply and the
Decision it must become.

    python tools/decidertest.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vb import backends, decider, registry  # noqa: E402
from vb.router import Match  # noqa: E402

HOME_DIR = str(Path.home())

CASES = [
    # (request, canned reply, expected (action, skill, key arg or None))
    ("open youtube", '{"action":"skill","skill":"open_site","args":{"url":"https://www.youtube.com"}}',
     ("skill", "open_site", ("url", "https://www.youtube.com"))),
    ("weather in delhi", '{"action":"web_search","args":{"query":"weather Delhi"}}',
     ("skill", "web_search", ("query", "weather Delhi"))),
    ("weather in delhi", '{"action":"answer","text":"I don\'t have real-time data."}',
     ("skill", "web_search", ("query", "weather in delhi"))),
    ("weather in delhi", '{"action":"skill","skill":"whats_in","args":{"folder":"delhi"}}',
     ("loop", "", None)),
    ("what's in my home", '{"action":"skill","skill":"whats_in","args":{"folder":%s}}'
     % __import__("json").dumps(HOME_DIR), ("skill", "whats_in", ("folder", HOME_DIR))),
    ("hi", '```json\n{"action":"answer","text":"Hello!"}\n```', ("answer", "", None)),
    ("build me an app", '{"action":"loop"}', ("loop", "", None)),
    ("open it", '{"action":"skill","skill":"no_such_skill","args":{}}', None),
    ("anything", "not json at all", None),
]


def main() -> int:
    registry.load_all()
    candidates = [Match(skill=s, score=0.5, slots={}) for n in ("whats_in", "set_volume")
                  if (s := registry.get(n))]
    real = backends.ask_text
    failed = 0
    try:
        for prompt, reply, want in CASES:
            backends.ask_text = lambda *a, _r=reply, **k: _r
            got = decider.decide(prompt, candidates, [])
            if want is None:
                ok = got is None
            else:
                action, skill, arg = want
                ok = (got is not None and got.action == action and got.skill == skill
                      and (arg is None or got.args.get(arg[0]) == arg[1]))
            failed += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {prompt!r:22} {reply[:50]!r:55} -> {got}")
    finally:
        backends.ask_text = real
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
