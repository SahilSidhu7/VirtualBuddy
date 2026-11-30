"""The conversation and the working folder, from the chat.

"New session" clears the conversation, the working folder and any task left
unfinished. "Work in C:/dev/shop" makes a folder the place later requests run,
without having to start a task to do it. "Where are we" says both.
"""
from __future__ import annotations

import re

from vb import session
from vb.registry import Result, skill

_PATH = re.compile(r"[A-Za-z]:[\\/][^\"'<>|]*|~[\\/][^\"'<>|]*|%\w+%[^\"'<>|]*")


def _folder(text: str) -> dict:
    found = _PATH.search(text)
    if found:
        return {"path": found.group(0).strip().rstrip(".?!")}
    words = re.sub(r"^.*?\b(work in|switch to|cd( into)?|use|go to|open)\b\s*(the\s+)?"
                   r"(folder|directory|project)?\s*", "", text, flags=re.I)
    return {"path": words.strip(" .?!")}


@skill(
    "new_session",
    "Start a new conversation: forget this one, the working folder and any unfinished task",
    ["new session", "start a new session", "start fresh", "new chat",
     "forget this conversation", "clear the chat"],
    triggers=[r"\bnew (session|chat|conversation)\b", r"\bstart (over|fresh)\b",
              r"\bclear (the )?(chat|conversation)\b"],
)
def new_session(**_) -> Result:
    turns = session.turns()
    session.new()
    return Result(text="New session. I've cleared our conversation"
                       + (f" ({turns} exchanges)" if turns else "")
                       + " and the working folder.")


@skill(
    "work_in_folder",
    "Make a folder the working folder, so later requests run there",
    ["work in this folder", "switch to the project folder", "cd into my project",
     "use the folder C:/dev/shop", "let's work in my documents"],
    slots=_folder,
    triggers=[r"^\s*(work in|switch to|cd( into)?|use)\b.*(folder|directory|project|[a-z]:[\\/])",
              r"^\s*cd\s"],
)
def work_in_folder(path: str = "", **_) -> Result:
    if not path:
        return Result.fail("Which folder?", "Try: work in C:/dev/shop")
    from vb.library.files import _expand
    chosen = session.set_cwd(str(_expand(path)))
    return Result(text=f"Working in {chosen}.",
                  detail="Commands, scripts and new files go here until you pick "
                         "another folder or start a new session.")


@skill(
    "where_are_we",
    "Say which folder we are working in and what this session holds",
    ["where are we working", "what folder are we in", "what is the working folder",
     "pwd", "what were we doing"],
    triggers=[r"\b(working|current) (folder|directory)\b", r"^\s*pwd\s*$",
              r"\bwhat folder\b"],
)
def where_are_we(**_) -> Result:
    chosen = session.chosen_cwd()
    parked = session.unfinished()
    lines = [f"Working folder: {chosen}" if chosen else
             f"No working folder chosen; working across the PC from {session.cwd()}.",
             f"This session: {session.turns()} exchanges."]
    if parked:
        lines.append(f"Unfinished: “{parked['request'][:80]}” after {parked['steps']} "
                     "steps — say “continue” to carry on.")
    return Result(text="\n".join(lines))
