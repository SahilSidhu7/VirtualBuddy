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
CANDIDATES = 4

SYSTEM = """Route a request for a Windows desktop assistant. Reply with JSON only, one of:
{"action":"skill","skill":"<name>","args":{...}}  a candidate does the whole request; fill args with full URLs/paths ("open youtube" -> open_site url "https://www.youtube.com")
{"action":"loop"}  needs several steps, code, files, research+writing, or no candidate fits
{"action":"answer","text":"..."}  small talk or a short general-knowledge answer; never for this PC, files, apps, news, prices or lookups
Weather, news, prices, scores and other live facts -> web_search with a query. A candidate fits only if its description matches the intent, not a shared word. Folders: use the paths given, never guess. "Remind me" is remind_me. Candidates are best match first."""

# An "answer" that admits it cannot know is really a lookup.
_CANT_KNOW = re.compile(r"\b(real[- ]time|don'?t have (access|the ability)|can'?t (check|access|browse)|"
                        r"unable to (check|access|browse)|no access to|as of my (last|knowledge))\b", re.I)

# Offered on top of the router's picks when the request's shape calls for
# them. Without web_search among the candidates, "what's the weather in delhi"
# was sent to the folder lister because both say "in"; the rest only when the
# verb fits, since every line here is tokens on every call.
def _always_for(prompt: str) -> tuple[str, ...]:
    low = prompt.lower().strip()
    names = ["web_search"]
    if re.match(r"(please |can you )?(open|launch|start|go to|visit|take me to)\b", low):
        names += ["open_site", "open_app"]
    if re.search(r"\b(search|look up|find|play|watch)\b", low):
        names.append("search_site")
    if re.search(r"\b(research|compare|best|review)\b", low):
        names.append("research")
    return tuple(names)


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
    return f"- {sk.name}({args}): {sk.description[:100]}{flag}"


def decide(prompt: str, matches: list, history: list[dict] | None = None) -> Decision | None:
    """The fast model's choice, or None to fall back to the router."""
    from vb import backends
    from vb.registry import get
    from vb.router import Match
    candidates = list(matches[:CANDIDATES])
    for name in _always_for(prompt):
        skill = get(name)
        if skill and all(m.skill.name != name for m in candidates):
            candidates.append(Match(skill=skill, score=0.0, slots={}))
    if not candidates:
        listing = "(no skill matched)"
    else:
        listing = "\n".join(_describe(m) for m in candidates)
    recent = ""
    if history:
        turns = [f"{m['role']}: {m['content'][:150]}" for m in history[-2:]
                 if m.get("role") in ("user", "assistant")]
        recent = "Recent conversation:\n" + "\n".join(turns) + "\n\n"
    raw = backends.ask_text(
        f"{recent}{_context(prompt)}\nRequest: {prompt}\nCandidates:\n{listing}",
        system=SYSTEM, tier="fast", timeout=TIMEOUT, max_tokens=200)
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


_PLACES = re.compile(r"\b(folder|file|dir|directory|path|downloads|desktop|documents|"
                     r"pictures|photos|music|videos|drive)\b", re.I)


def _context(prompt: str = "") -> str:
    """The date and working folder; the user's folder paths only when the
    request is about files, so arguments are real paths, not guesses."""
    import time
    from pathlib import Path
    from vb import session
    out = f"Now: {time.strftime('%a %d %b %Y %H:%M')}."
    chosen = session.chosen_cwd()
    if chosen:
        out += f" Working folder: {chosen}."
    if _PLACES.search(prompt or ""):
        home = Path.home()
        out += f" Home: {home}. " + ", ".join(
            f"{n}: {home / n}" for n in ("Downloads", "Desktop", "Documents", "Pictures"))
    return out + "\n"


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
