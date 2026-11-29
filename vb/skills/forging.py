"""Asking the buddy to build itself blocks, and looking after the library.

Blocks are also proposed on their own after any run that worked (`vb.forge`),
and kept only when the user says Save. These skills are for doing it on
purpose — "make a tool that counts lines of code in a folder" is itself the
yes, so that path saves without asking twice — and for seeing and pruning
what the library holds.
"""
from __future__ import annotations

import re

from vb import forge, library, loop, progress
from vb.registry import Result, skill

_MAKE = re.compile(
    r"^.*?\b(?:make|build|create|write|teach yourself|learn)\b"
    r"(?:\s+(?:me|yourself))?(?:\s+an?)?(?:\s+new)?\s+(?:tool|skill|block|way)?\s*"
    r"(?:that|which|to|for|how to)?\s*", re.I)


def _task(text: str) -> dict:
    return {"task": _MAKE.sub("", text, count=1).strip(" .?!")}


@skill(
    "forge_tool",
    "Build reusable blocks for a job, test them, and keep them for next time",
    ["make a tool that", "build yourself a tool to", "create a skill that",
     "learn how to", "teach yourself to", "make a new tool for",
     "write a tool which"],
    slots=_task,
    triggers=[r"\b(make|build|create|write)\b.*\b(tool|skill|block)\b",
              r"\b(learn how to|teach yourself)\b"],
    slow=True,
)
def forge_tool(task: str = "", **_) -> Result:
    task = (task or "").strip()
    if not task:
        return Result.fail("What should the tool do?",
                           "Try: make a tool that counts lines of code in a folder")
    progress.say("Working it out the long way first…")
    outcome = loop.run(task)
    if not (outcome.ok and outcome.answer):
        return Result.fail("I could not do that yet, so there is nothing to "
                           "turn into a tool.", outcome.note)
    progress.say("Turning that into reusable blocks…")
    proposal, why = forge.propose(outcome)
    head = outcome.answer.strip()
    if not proposal:
        return Result(text=head, detail=f"Nothing kept: {why}")
    saved = forge.save(proposal)       # asking for a tool was the yes
    return Result(text=f"{head}\n\n{saved} Next time this is one quick step.",
                  detail=proposal.summary().replace(" Save them?", ""))


@skill(
    "list_learned_tools",
    "Show the blocks and shortcuts I have built for myself",
    ["what tools have you made", "list your learned tools", "show your tools",
     "what have you learned", "which skills did you build", "show your blocks"],
    triggers=[r"\b(tools|skills|blocks)\b.*\b(made|built|learned|learnt)\b",
              r"\blearned tools\b"],
)
def list_learned_tools(**_) -> Result:
    meta = library.read_meta()
    blocks = library.load()
    mine = [n for n in blocks if n in meta]
    if not mine:
        shipped = len(blocks)
        return Result(text=f"I have not saved any blocks of my own yet "
                           f"({shipped} come built in). They appear after I solve "
                           f"something new and you say Save, or ask me to make one.")
    recipes = [n for n in mine if meta[n].get("kind") == "recipe"]
    plain = [n for n in mine if n not in recipes]
    lines = []
    if recipes:
        lines.append("Shortcuts for whole tasks:")
        for n in recipes:
            m = meta[n]
            lines.append(f"  {n} — {m.get('description') or library.signature(blocks[n])}"
                         f"  (used {m.get('uses', 0)}x"
                         + (f", failed {m['fails']}x" if m.get("fails") else "") + ")")
    if plain:
        lines.append("Building blocks:")
        lines += [f"  {library.signature(blocks[n])}" for n in plain]
    return Result(text=f"{len(mine)} things I built and you kept:\n" + "\n".join(lines),
                  detail=f"Stored in {library.user_dir()}")


@skill(
    "forget_learned_tool",
    "Delete one of the blocks or shortcuts I built for myself",
    ["forget the tool", "delete your tool", "remove the learned tool",
     "unlearn", "delete the block"],
    slots=lambda text: {"name": (re.findall(r"[a-z][a-z0-9_]{2,}", text.lower())
                                 or [""])[-1]},
    triggers=[r"\b(forget|delete|remove|unlearn)\b.*\b(tool|block|shortcut)\b"],
    danger=True,
)
def forget_learned_tool(name: str = "", **_) -> Result:
    if name in library.read_meta() and forge.remove(name):
        return Result(text=f"Deleted {name}.")
    mine = ", ".join(n for n in library.read_meta() if n in library.load())
    return Result.fail(f"I have no block called {name} of my own.",
                       f"I have: {mine}" if mine else "Built-in blocks cannot be deleted.")
