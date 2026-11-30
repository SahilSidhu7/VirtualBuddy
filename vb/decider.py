"""One quick model call that decides what a request should do.

The router is fast but literal. It scores sentence shapes, and a regular
expression then picks arguments out of the words. That is how "open whatsapp"
went to a Start-menu lookup that could not see Store apps, and "open
youtube" became a search for the word youtube. A small model reading the same
request, with the candidate skills in front of it, knows youtube is
youtube.com and perplexity is perplexity.ai.

So: the router picks the candidates (cheap, under a millisecond), and the fast
model picks one of them and fills in its arguments, or says the job needs the
agent loop, or answers a plain question itself. One call on the fast tier,
with reasoning off, is about a second. If it is slow or fails, the router's
own choice stands, so this can only make routing better, never stop it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

TIMEOUT = 8
CANDIDATES = 6

SYSTEM = """You route requests for a desktop assistant on the user's Windows PC.
Pick ONE action and reply with JSON only.

{"action": "skill", "skill": "<name>", "args": {...}}
    One of the candidate skills does the whole request. Fill its arguments
    from the request, resolving what the user means: "open youtube" ->
    open_site with url "https://www.youtube.com"; "open whatsapp" -> open_app
    with target "whatsapp". Use full URLs and full Windows paths.
{"action": "loop"}
    The request needs several steps, code, files, research plus writing, or
    no candidate fits. The full agent will handle it.
{"action": "answer", "text": "..."}
    Small talk, or a general-knowledge question answerable in a few
    sentences from what you know. NEVER for anything about this PC, the
    user's files, apps, current events, prices or anything that needs
    looking up — those are a skill or the loop.

A candidate only fits if its description matches what the user wants —
not just a word in common ("what's the weather in delhi" is a web search, not
a folder listing). If none truly fits, choose the loop. Several sites at
once: open_site with url as a comma-separated list. Folders: use the paths
given below, never guess one. "Remind me ..." is remind_me (a notification),
never schedule_task. Candidates are listed best match first."""

# An "answer" that admits it cannot know is really a lookup.
_CANT_KNOW = re.compile(r"\b(real[- ]time|don'?t have (access|the ability)|can'?t (check|access|browse)|"
                        r"unable to (check|access|browse)|no access to|as of my (last|knowledge))\b", re.I)

# Always offered, whatever the router scored: the general-purpose skills a
# request can fall back on. Without web_search among the candidates, "what's
# the weather in delhi" was sent to the folder lister because both say "in".
ALWAYS = ("web_search", "research", "open_site", "open_app")


@dataclass
class Decision:
    action: str                    # skill | loop | answer
    skill: str = ""
    args: dict = field(default_factory=dict)
    text: str = ""


def _describe(match) -> str:
    sk = match.skill
    params = (sk.schema or {}).get("params") if sk.schema else None
    if params is None:
        import inspect
        try:
            params = {n: {} for n, p in inspect.signature(sk.run).parameters.items()
                      if not n.startswith("_") and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)}
        except (TypeError, ValueError):
            params = {}
    args = ", ".join(f"{k}: {v.get('type', 'string')}" if isinstance(v, dict) else k
                     for k, v in params.items())
    flag = " [asks first]" if sk.danger else ""
    return f"- {sk.name}({args}): {sk.description[:160]}{flag}"


def decide(prompt: str, matches: list, history: list[dict] | None = None) -> Decision | None:
    """The fast model's choice, or None to fall back to the router."""
    from vb import backends
    from vb.registry import get
    from vb.router import Match
    candidates = list(matches[:CANDIDATES])
    for name in ALWAYS:
        skill = get(name)
        if skill and all(m.skill.name != name for m in candidates):
            candidates.append(Match(skill=skill, score=0.0, slots={}))
    if not candidates:
        listing = "(no skill matched)"
    else:
        listing = "\n".join(_describe(m) for m in candidates)
    recent = ""
    if history:
        turns = [f"{m['role']}: {m['content'][:200]}" for m in history[-4:]
                 if m.get("role") in ("user", "assistant")]
        recent = "Recent conversation:\n" + "\n".join(turns) + "\n\n"
    raw = backends.ask_text(
        f"{recent}{_context()}\n\nRequest: {prompt}\n\nCandidate skills:\n{listing}",
        system=SYSTEM, tier="fast", timeout=TIMEOUT, max_tokens=350)
    data = _json(raw or "")
    if not data:
        return None
    action = str(data.get("action", "")).lower()
    if action not in ("skill", "loop", "answer") and any(m.skill.name == action for m in candidates):
        # {"action": "web_search", "args": {...}}: the skill named as the action.
        data["skill"], action = action, "skill"
    if action == "skill":
        name = str(data.get("skill", ""))
        chosen = next((m for m in candidates if m.skill.name == name), None)
        if not chosen:
            return None                    # a skill it was not offered
        args = _clean_args(chosen.skill, data.get("args") if isinstance(data.get("args"), dict) else {})
        if _bad_folder(args):
            # "what's the weather in delhi" -> whats_in(folder="delhi"): a word,
            # not a place on this PC. The loop can work out what was meant.
            return Decision("loop")
        return Decision("skill", name, args)
    if action == "answer" and str(data.get("text", "")).strip():
        text = str(data["text"]).strip()
        if _CANT_KNOW.search(text):
            # "I don't have real-time data" for the weather: look it up.
            return Decision("skill", "web_search", {"query": prompt}) if get("web_search") \
                else Decision("loop")
        return Decision("answer", text=text)
    if action == "loop":
        return Decision("loop")
    return None


def _context() -> str:
    """Where things are on this PC, so arguments are real paths, not guesses
    ("C:\\Users\\Public\\Downloads" was one)."""
    import time
    from pathlib import Path
    from vb import session
    home = Path.home()
    folders = ", ".join(f"{n}: {home / n}" for n in
                        ("Downloads", "Desktop", "Documents", "Pictures", "Music", "Videos"))
    chosen = session.chosen_cwd()
    return (f"Today is {time.strftime('%A %d %B %Y, %H:%M')}. Home: {home}. {folders}. "
            + (f"Working folder: {chosen}." if chosen else "No working folder chosen."))


_FOLDER_ARGS = ("folder", "directory", "dir")


def _bad_folder(args: dict) -> bool:
    """A folder argument that is not an existing folder on this PC."""
    import os
    for key in _FOLDER_ARGS:
        value = args.get(key)
        if isinstance(value, str) and value:
            path = os.path.expandvars(os.path.expanduser(value))
            if not (os.path.isdir(path) or os.path.isdir(os.path.join(os.path.expanduser("~"), path))):
                return True
    return False


def _clean_args(skill, args: dict) -> dict:
    """Only the arguments the skill takes; drop empty ones."""
    import inspect
    if skill.schema:
        allowed = set((skill.schema.get("params") or {}).keys())
    else:
        try:
            sig = inspect.signature(skill.run).parameters
            allowed = {n for n, p in sig.items()
                       if not n.startswith("_") and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)}
            if any(p.kind == p.VAR_KEYWORD for p in sig.values()) and not allowed:
                allowed = set(args)
        except (TypeError, ValueError):
            allowed = set(args)
    return {k: v for k, v in args.items() if k in allowed and v not in (None, "")}


def _json(text: str) -> dict | None:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        out = json.loads(text[start:end + 1])
        return out if isinstance(out, dict) else None
    except json.JSONDecodeError:
        return None
