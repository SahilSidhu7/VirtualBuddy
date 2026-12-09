"""Reading a request without a model.

The first stage of every request, and free: regexes and lookups, no tokens.

* `steps(text)` — a request that asks for several things becomes several
  steps, in order. "open youtube and search for 100 days of coding" used to
  match one skill (open_site), run it, and drop the rest. Steps that refine
  each other merge back into one: opening a site and then searching is a
  search *on that site*.
* `site_search(text)` — "search X on youtube", "play X on spotify",
  "youtube search X" → (site, query). The search page is one URL away; no
  browser driving, no model.
* `smalltalk(text)` — "hi", "thanks": a canned reply, not a model call.
* `when(text)` — "in 10 minutes", "at 5pm", "tomorrow at 9" → a timestamp.
* `quick_args(fn, text)` — fill a function's parameters from the request by
  their names and types (percent ← a number, folder ← a known folder or a
  path, at ← a time). When every required one is filled the model is not
  asked to read the arguments.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, quote_plus

# --------------------------------------------------------------- site search
# Where a search on each site lives. {q} is the query, URL-encoded.
SITE_SEARCH = {
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "google": "https://www.google.com/search?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "brave": "https://search.brave.com/search?q={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "flipkart": "https://www.flipkart.com/search?q={q}",
    "github": "https://github.com/search?q={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={q}",
    "spotify": "https://open.spotify.com/search/{p}",
    "twitter": "https://x.com/search?q={q}",
    "x": "https://x.com/search?q={q}",
    "linkedin": "https://www.linkedin.com/search/results/all/?keywords={q}",
    "stackoverflow": "https://stackoverflow.com/search?q={q}",
    "stack overflow": "https://stackoverflow.com/search?q={q}",
    "google maps": "https://www.google.com/maps/search/{p}",
    "maps": "https://www.google.com/maps/search/{p}",
    "google images": "https://www.google.com/search?tbm=isch&q={q}",
    "images": "https://www.google.com/search?tbm=isch&q={q}",
    "netflix": "https://www.netflix.com/search?q={q}",
    "instagram": "https://www.instagram.com/explore/search/keyword/?q={q}",
    "pinterest": "https://www.pinterest.com/search/pins/?q={q}",
    "imdb": "https://www.imdb.com/find/?q={q}",
    "npm": "https://www.npmjs.com/search?q={q}",
    "pypi": "https://pypi.org/search/?q={q}",
    "gmail": "https://mail.google.com/mail/u/0/#search/{p}",
    "chatgpt": "https://chatgpt.com/?q={q}",
    "perplexity": "https://www.perplexity.ai/search?q={q}",
}
_SITE_NAMES = sorted(SITE_SEARCH, key=len, reverse=True)
_SITE_RX = "|".join(re.escape(s) for s in _SITE_NAMES)


def search_url(site: str, query: str) -> str:
    template = SITE_SEARCH.get(site.lower().strip())
    if not template:
        return SITE_SEARCH["google"].format(q=quote_plus(f"site:{site} {query}"))
    return template.format(q=quote_plus(query), p=quote(query))


_POLITE = re.compile(r"^\s*(?:(?:hey|hi|ok|okay)\s+)?(?:buddy[,\s]+)?(?:please\s+|can you\s+|could you\s+|"
                     r"would you\s+|i want (?:you )?to\s+|i wanna\s+|let'?s\s+)*", re.I)
_SEARCH_VERB = r"(?:search(?: for)?|look up|look for|find|play|watch|listen to|show me)"
_SITE_PATTERNS = [
    # search for X on youtube / play X on spotify
    re.compile(rf"^{_SEARCH_VERB}\s+(?P<q>.+?)\s+(?:on|in|at|using)\s+(?P<site>{_SITE_RX})\s*$", re.I),
    # search youtube for X
    re.compile(rf"^(?:search|look up|check)\s+(?P<site>{_SITE_RX})\s+(?:for\s+)?(?P<q>.+)$", re.I),
    # youtube search X / youtube X (only with a search verb)
    re.compile(rf"^(?P<site>{_SITE_RX})\s+(?:search|look up|find|play)\s+(?:for\s+)?(?P<q>.+)$", re.I),
    # open youtube and search for X
    re.compile(rf"^(?:open|go to|visit|launch|start)\s+(?P<site>{_SITE_RX})\s*(?:,|and|then|and then)\s+"
               rf"{_SEARCH_VERB}\s+(?:for\s+)?(?P<q>.+)$", re.I),
]


def _clean(text: str) -> str:
    return _POLITE.sub("", (text or "").strip()).strip().rstrip("?.! ")


def site_search(text: str) -> tuple[str, str] | None:
    """(site, query) when the request is a search on a named site."""
    t = _clean(text)
    for rx in _SITE_PATTERNS:
        m = rx.match(t)
        if m:
            q = m.group("q").strip().strip("\"'“”")
            q = re.sub(r"\s+(?:videos?|songs?|results?)$", "", q, flags=re.I) or q
            if q and q.lower() not in ("it", "that", "this"):
                return m.group("site").lower(), q
    return None


# ------------------------------------------------------------------- steps
# Words that start an action. "and" only splits a request when one of these
# follows it, so "find photos and videos" stays one step.
ACTION = (r"open|launch|start|run|search|google|look up|find|play|watch|remind|set|turn|"
          r"mute|unmute|close|quit|kill|exit|take|show|tell|check|read|summari[sz]e|"
          r"download|create|make|move|copy|rename|delete|send|lock|go to|visit|type|"
          r"click|list|organi[sz]e|install|uninstall|schedule|add|write|save|"
          r"increase|decrease|lower|raise|switch|minimi[sz]e|maximi[sz]e|empty|clean")
_SPLIT = re.compile(
    rf"\s*(?:;|\band then\b|,?\s*\bthen\b|\bafter that\b|,\s*and\b(?=\s+(?:{ACTION})\b)|"
    rf"\band\b(?=\s+(?:also\s+)?(?:{ACTION})\b)|,\s*(?=(?:{ACTION})\b))\s*", re.I)


def split(text: str) -> list[str]:
    """The request as separate actions, in order."""
    parts = [p.strip(" ,") for p in _SPLIT.split(text or "") if p and p.strip(" ,")]
    return parts or [text.strip()]


_OPEN_SITE = re.compile(rf"^(?:open|go to|visit|launch|start)\s+(?P<site>{_SITE_RX})\s*$", re.I)
_OPEN_ANY = re.compile(r"^(?:open|launch|start|go to)\s+(?P<name>[\w .-]{2,30})$", re.I)
_BARE_SEARCH = re.compile(rf"^{_SEARCH_VERB}\s+(?:for\s+)?(?P<q>.+)$", re.I)


def steps(text: str) -> list[str]:
    """`split`, then merge a step into the one before when it only refines
    it: "open youtube" + "search for X" is "search for X on youtube"."""
    out: list[str] = []
    for part in split(_clean(text)):
        part = _clean(part)
        if out:
            prev = _OPEN_SITE.match(out[-1]) or _OPEN_ANY.match(out[-1])
            bare = _BARE_SEARCH.match(part)
            if prev and bare and not site_search(part):
                site = (prev.groupdict().get("site") or prev.group("name")).lower().strip()
                if site in SITE_SEARCH:
                    out[-1] = f"search for {bare.group('q')} on {site}"
                    continue
        out.append(part)
    return out


# --------------------------------------------------------------- smalltalk
_SMALLTALK = [
    (re.compile(r"^(hi+|hello+|hey+|yo|hiya|good (morning|afternoon|evening))[!. ]*(buddy)?[!. ]*$", re.I),
     "Hi! What should I do?"),
    (re.compile(r"^(thanks?|thank you|thx|ty|cheers)( (so|very) much)?( buddy)?[!. ]*$", re.I),
     "Any time."),
    (re.compile(r"^(ok|okay|cool|nice|great|got it|alright)[!. ]*$", re.I), "👍"),
    (re.compile(r"^(bye|goodbye|see you|cya)[!. ]*$", re.I), "Bye! I'm here when you need me."),
    (re.compile(r"^(who are you|what are you|what can you do)\??$", re.I),
     "I'm VirtualBuddy. I open apps and sites, search, manage files, set "
     "reminders, control the PC, and work through bigger jobs step by step. "
     "Type /help for commands."),
]


def smalltalk(text: str) -> str | None:
    t = (text or "").strip()
    for rx, reply in _SMALLTALK:
        if rx.match(t):
            return reply
    return None


# ------------------------------------------------------------------- time
_IN = re.compile(r"\bin\s+(?:a|an|(\d+(?:\.\d+)?))\s*(sec|second|min|minute|hr|hour|day)s?\b", re.I)
_AT = re.compile(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I)
_DAILY = re.compile(r"\b(?:every ?day|daily|each day)\b(?:\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?", re.I)
_REPEAT = re.compile(r"\b(every|each|weekdays?|weekends?|weekly|monthly|hourly)\b", re.I)


def _hm(h: str, m: str | None, ampm: str | None) -> tuple[int, int]:
    hour, minute = int(h), int(m or 0)
    if ampm:
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    return hour, minute


def when(text: str, now: datetime | None = None) -> str:
    """'YYYY-MM-DD HH:MM' for "in 10 minutes", "at 5pm", "tomorrow at 9",
    or '' when the request names no time."""
    now = now or datetime.now()
    m = _IN.search(text)
    if m:
        n = float(m.group(1) or 1)
        unit = m.group(2).lower()[:2]
        delta = {"se": timedelta(seconds=n), "mi": timedelta(minutes=n),
                 "hr": timedelta(hours=n), "ho": timedelta(hours=n),
                 "da": timedelta(days=n)}[unit]
        return (now + delta).strftime("%Y-%m-%d %H:%M")
    m = _AT.search(text)
    # "every weekday at 9" is a schedule, not one time at 9.
    if m and not _DAILY.search(text) and not _REPEAT.search(text):
        hour, minute = _hm(*m.groups())
        if hour > 23 or minute > 59:
            return ""
        day = now + timedelta(days=1) if re.search(r"\btomorrow\b", text, re.I) else now
        at = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now and not re.search(r"\btomorrow\b", text, re.I):
            at += timedelta(days=1)
        return at.strftime("%Y-%m-%d %H:%M")
    return ""


def daily(text: str) -> str:
    m = _DAILY.search(text)
    if not m or not m.group(1):
        return ""
    hour, minute = _hm(m.group(1), m.group(2), m.group(3))
    return f"{hour:02d}:{minute:02d}"


_TIME_WORDS = re.compile(
    rf"{_IN.pattern}|{_AT.pattern}|{_DAILY.pattern}|\btomorrow\b|\btoday\b|\btonight\b", re.I)


def reminder_text(text: str) -> str:
    """What to be reminded of: "remind me in 5 min to drink water" → "drink water"."""
    t = _TIME_WORDS.sub(" ", _clean(text))
    m = re.search(r"\b(?:remind|alert|notify|ping)\s+(?:me\s+)?(?:to|about|that|of)?\s*(.+)$", t, re.I)
    rest = (m.group(1) if m else t).strip()
    rest = re.sub(r"^(?:to|about|that|of)\s+", "", rest, flags=re.I)
    return " ".join(rest.split()).strip(" ,.")


# ---------------------------------------------------------------- folders
_KNOWN_DIRS = ("downloads", "desktop", "documents", "pictures", "music", "videos",
               "home", "onedrive")
_PATH = re.compile(r"[\"']?((?:[A-Za-z]:[\\/]|~[\\/]|\\\\)[^\"'\n]*?)[\"']?(?=\s+(?:and|then|to|into|by)\b|[,;]|\s*$)")


def folder(text: str) -> str:
    """A folder the request names: a typed path, or Downloads/Desktop/…"""
    m = _PATH.search(text or "")
    if m:
        return m.group(1).rstrip(" .?")
    low = (text or "").lower()
    for name in _KNOWN_DIRS:
        if re.search(rf"\b{name}\b", low):
            home = Path.home()
            path = home if name == "home" else home / name.title()
            if name == "onedrive":
                path = home / "OneDrive"
            return str(path)
    return ""


# ------------------------------------------------------------ quick args
_NUMBER = re.compile(r"(-?\d+(?:\.\d+)?)\s*%?")
_NUMERIC = {"percent", "level", "volume", "value", "brightness", "amount", "n",
            "count", "number", "limit", "seconds", "minutes", "hours", "every_minutes",
            "every_hours", "delay_seconds"}
_FOLDERISH = {"folder", "path", "dir", "directory", "source", "src", "where", "place",
              "dest_folder", "dest", "destination", "dest_root"}
_TEXTISH = {"query", "q", "search", "term", "keywords", "name", "target", "title",
            "app", "ssid", "tab"}
_SWITCHES = {"on", "enable", "enabled", "dark", "mute", "muted"}
_VERBS_RX = re.compile(r"^(?:\w+\s+){0,1}?(?:open|launch|start|close|quit|kill|focus|switch to|"
                       r"search(?: for)?|find|look for|install|uninstall|connect to|play)\s+", re.I)


def _remainder(text: str) -> str:
    t = _clean(text)
    t = _VERBS_RX.sub("", t)
    t = re.sub(r"^(?:the|my|a|an)\s+", "", t, flags=re.I)
    return t.strip(" .?\"'")


def quick_args(fn, text: str) -> tuple[dict, bool]:
    """Arguments for `fn` read from `text` by parameter name and type, and
    whether every required parameter got a value."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}, False
    args: dict = {}
    low = (text or "").lower()
    is_remind = getattr(fn, "__name__", "").startswith("remind")
    for name, p in params.items():
        if p.kind in (p.VAR_KEYWORD, p.VAR_POSITIONAL):
            continue
        ann = p.annotation if p.annotation is not inspect.Parameter.empty else None
        ann_s = str(ann or "")
        value = None
        if name in ("at", "when", "once_at", "time"):
            value = when(text) or None
        elif name == "daily":
            value = daily(text) or None
        elif is_remind and name in ("text", "message", "what"):
            value = reminder_text(text) or None
        elif name in _NUMERIC or ann_s in ("int", "float", "<class 'int'>", "<class 'float'>"):
            nums = _NUMBER.findall(text)
            if nums and (name in _NUMERIC or p.default is inspect.Parameter.empty):
                raw = nums[0]
                value = float(raw) if "float" in ann_s else int(float(raw))
        elif name in _FOLDERISH:
            value = folder(text) or None
        elif name == "url":
            from vb import slots
            value = slots.first_url(text)
        elif name in _SWITCHES or ("bool" in ann_s and name in ("on",)):
            if re.search(r"\b(off|disable|light|unmute|stop)\b", low):
                value = False
            elif re.search(r"\b(on|enable|dark|mute)\b", low):
                value = True
        elif name in _TEXTISH and p.default is inspect.Parameter.empty:
            value = _remainder(text) or None
        if value is not None:
            args[name] = value
    required = [n for n, p in params.items()
                if p.default is inspect.Parameter.empty
                and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)]
    complete = all(n in args for n in required)
    if is_remind and not (args.get("at") or args.get("daily")):
        complete = False
    return args, complete


# ------------------------------------------------------------------ parse
QUESTION = re.compile(r"^(what|who|why|how|when|where|which|is|are|does|do|can|should|explain|define)\b", re.I)


@dataclass
class Parsed:
    text: str
    steps: list[str] = field(default_factory=list)
    smalltalk: str | None = None
    question: bool = False


def parse(text: str) -> Parsed:
    clean = _clean(text)
    return Parsed(text=text, steps=steps(text), smalltalk=smalltalk(text),
                  question=bool(QUESTION.match(clean)))
