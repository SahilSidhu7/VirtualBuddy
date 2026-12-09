"""Opening apps, sites and folders on this machine."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import webbrowser
from urllib.parse import quote_plus
from difflib import get_close_matches
from pathlib import Path

from vb import slots
from vb.registry import Result, skill

OPEN_VERBS = ("open", "launch", "start", "run", "fire")

# Names Windows knows how to start directly, whatever the install path is.
KNOWN = {
    "chrome": "chrome", "edge": "msedge", "firefox": "firefox",
    "notepad": "notepad", "calculator": "calc", "calc": "calc",
    "paint": "mspaint", "explorer": "explorer", "files": "explorer",
    "file explorer": "explorer", "task manager": "taskmgr",
    "cmd": "cmd", "terminal": "wt", "powershell": "powershell",
    "settings": "ms-settings:", "control panel": "control",
    "vscode": "code", "vs code": "code", "code": "code",
    "spotify": "spotify:", "steam": "steam://open/main",
}

SITES = {
    "youtube": "https://www.youtube.com", "gmail": "https://mail.google.com",
    "github": "https://github.com", "reddit": "https://www.reddit.com",
    "twitter": "https://x.com", "x": "https://x.com",
    "maps": "https://maps.google.com", "google maps": "https://maps.google.com",
    "drive": "https://drive.google.com", "google drive": "https://drive.google.com",
    "docs": "https://docs.google.com", "calendar": "https://calendar.google.com",
    "amazon": "https://www.amazon.com", "netflix": "https://www.netflix.com",
    "chatgpt": "https://chatgpt.com", "claude": "https://claude.ai",
    "linkedin": "https://www.linkedin.com", "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com", "outlook": "https://outlook.live.com",
    "stack overflow": "https://stackoverflow.com", "stackoverflow": "https://stackoverflow.com",
    "hacker news": "https://news.ycombinator.com", "wikipedia": "https://www.wikipedia.org",
}

# Apps with a web version, for when the app is not installed: "open whatsapp"
# on a PC without it should still get somewhere useful.
WEB_VERSIONS = {
    "whatsapp": "https://web.whatsapp.com", "telegram": "https://web.telegram.org",
    "spotify": "https://open.spotify.com", "discord": "https://discord.com/app",
    "slack": "https://app.slack.com", "teams": "https://teams.microsoft.com",
    "microsoft teams": "https://teams.microsoft.com", "notion": "https://www.notion.so",
    "figma": "https://www.figma.com", "zoom": "https://app.zoom.us",
    "outlook": "https://outlook.live.com", "word": "https://www.office.com/launch/word",
    "excel": "https://www.office.com/launch/excel", "netflix": "https://www.netflix.com",
    "youtube": "https://www.youtube.com", "instagram": "https://www.instagram.com",
    "messenger": "https://www.messenger.com", "skype": "https://web.skype.com",
}


def _open_url(url: str) -> None:
    """In the default browser. `webbrowser` can pick whichever browser it
    finds first; on Windows the shell's default handler is the user's choice."""
    if sys.platform == "win32":
        os.startfile(url)                                     # noqa: S606
    else:
        webbrowser.open(url)


# ------------------------------------------------------------------- apps
def _start_apps() -> dict[str, str]:
    """Every app in the Start menu, Store apps included: name -> AppID.

    The Start Menu folders only hold classic shortcuts, so Store apps —
    WhatsApp, Netflix, Spotify from the Store, Calculator — were invisible
    and "open whatsapp" said there was no such app. Get-StartApps lists all
    of them, and `shell:AppsFolder\\<AppID>` launches any of them."""
    if sys.platform != "win32":
        return {}
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | ForEach-Object { $_.Name + \"`t\" + $_.AppID }"],
            capture_output=True, text=True, timeout=20, encoding="utf-8",
            errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return {}
    apps = {}
    for line in out.stdout.splitlines():
        name, _, app_id = line.partition("\t")
        if name.strip() and app_id.strip():
            apps.setdefault(name.strip().lower(), app_id.strip())
    return apps


_apps: dict[str, str] | None = None
_apps_at = 0.0


def _app_index() -> dict[str, str]:
    global _apps, _apps_at
    import time
    if _apps is None or time.time() - _apps_at > 600:
        _apps, _apps_at = _start_apps(), time.time()
    return _apps


def _find_app(name: str) -> tuple[str, str] | None:
    """(display name, AppID) for the closest installed app, or None."""
    apps = _app_index()
    if name in apps:
        return name, apps[name]
    keys = get_close_matches(name, list(apps), n=1, cutoff=0.8)
    if keys:
        return keys[0], apps[keys[0]]
    words = [k for k in apps if k.split()[:1] == [name] or k.startswith(name + " ")]
    if words:                                  # "visual studio" -> "visual studio code"
        best = min(words, key=len)
        return best, apps[best]
    return None


@skill(
    "open_app",
    "Open an application installed on this computer (falls back to its website)",
    ["open chrome", "launch spotify", "start notepad", "run the calculator",
     "open vs code", "fire up steam", "open whatsapp"],
    slots=lambda t: {"target": slots.after(t, OPEN_VERBS)}, tags=["local"],
    # "open chrome" is an app; "open C:/…/readme.md" is a file. The router
    # replaces a typed path with the token "path", so this declines those.
    triggers=[r"^\s*(open|launch|start|run|fire up)\b(?!.*\b(path|link)\b)"],
)
def open_app(target: str = "", **_) -> Result:
    name = re.sub(r"\b(the|app|application|my)\b", "", (target or "").lower()).strip()
    if not name:
        return Result.fail("Which app?", "Try: open chrome")

    if name in KNOWN and name not in ("spotify",):
        try:
            _launch(KNOWN[name])
            return Result(text=f"Opened {name}.")
        except OSError:
            pass                              # try the Start list below

    found = _find_app(name)
    if found:
        label, app_id = found
        try:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return Result(text=f"Opened {label.title() if label.islower() else label}.")
        except OSError as exc:
            return Result.fail(f"Couldn't start {label}.", str(exc))

    web = WEB_VERSIONS.get(name) or SITES.get(name)
    if web:
        _open_url(web)
        return Result(text=f"{name.title()} isn't installed, so I opened {web} in your browser.")

    url = _resolve_site(name)
    if url:
        _open_url(url)
        return Result(text=f"There's no app called “{name}”, so I opened {url}.")
    return Result.fail(f"No app called “{name}”.",
                       "Say the name as it appears in the Start menu.")


# ------------------------------------------------------------------ sites
def _resolve_site(name: str) -> str | None:
    """A name to a real address: the known list, then name.com if that
    site answers. "open youtube" means youtube.com, not a search for the
    word youtube."""
    key = name.lower().strip().removeprefix("the ").strip()
    if key in SITES:
        return SITES[key]
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?", key):
        return "https://" + key
    slug = re.sub(r"[^a-z0-9]", "", key)
    if not slug or len(key.split()) > 3:
        return None
    for candidate in (f"https://www.{slug}.com", f"https://{slug}.com"):
        try:
            import urllib.request
            req = urllib.request.Request(candidate, method="HEAD",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4) as r:
                if r.status < 400:
                    return candidate
        except Exception:
            continue
    return None


@skill(
    "open_site",
    "Open a website in the default browser (a name like youtube becomes youtube.com)",
    ["open youtube", "go to github.com", "take me to reddit",
     "open https://news.ycombinator.com", "visit amazon", "open youtube in my browser"],
    slots=lambda t: {"url": slots.first_url(t),
                     "name": slots.after(t, OPEN_VERBS + ("visit", "goto", "to"))},
    tags=["web"],
)
def open_site(url: str = "", name: str = "", **_) -> Result:
    urls = [u.strip() for u in re.split(r"[,\s]+", url or "") if u.strip()]
    if len(urls) > 1:
        # "open youtube and github" — one tab each.
        for u in urls[:8]:
            _open_url(u if "://" in u else "https://" + u)
        return Result(text=f"Opened {len(urls[:8])} tabs: " + ", ".join(urls[:8]))
    name = re.sub(r"\b(in|on|with|using)\s+(my\s+)?(default\s+)?(browser|chrome|brave|edge)\b",
                  "", name or "", flags=re.I).strip()
    target = url or _resolve_site(name)
    if target:
        _open_url(target)
        return Result(text=f"Opened {target} in your browser.")
    if name:
        search = f"https://www.google.com/search?q={quote_plus(name)}"
        _open_url(search)
        return Result(text=f"I couldn't find a site called “{name}”, so I searched for it.",
                      detail=search)
    return Result.fail("Which site?", "Try: open youtube")


def _site_slots(text: str) -> dict:
    from vb import nlp
    found = nlp.site_search(text)
    return {"site": found[0], "query": found[1]} if found else {}


@skill(
    "search_site",
    "Search inside a website (YouTube, Amazon, GitHub, Reddit, Spotify, Wikipedia, "
    "Google, maps…) and open the results page in the default browser",
    ["search for lofi beats on youtube", "open youtube and search for python tutorials",
     "play lofi on spotify", "search amazon for usb c cable", "youtube search mrbeast",
     "look up react hooks on github", "find pizza near me on google maps",
     "search wikipedia for alan turing"],
    slots=_site_slots,
    tags=["web"],
    triggers=[r"\b(search|look up|find|play|watch)\b.{1,80}\b(on|in)\s+(youtube|spotify|amazon|"
              r"github|reddit|wikipedia|google|maps|twitter|linkedin|flipkart|netflix)\b",
              r"\b(youtube|spotify|amazon|github|reddit|wikipedia)\s+(search|for)\b"],
)
def search_site(site: str = "", query: str = "", **_) -> Result:
    from vb import nlp
    if not site or not query:
        return Result.fail("Search what, and where?",
                           "Try: search for lofi beats on youtube")
    url = nlp.search_url(site, query)
    _open_url(url)
    return Result(text=f"Searched {site} for “{query}”.", detail=url)


@skill(
    "open_folder",
    "Open a folder in the file manager",
    ["open my downloads", "show me the desktop folder", "open documents",
     "take me to my pictures folder"],
    slots=lambda t: {"name": slots.after(t, OPEN_VERBS + ("show", "goto"))},
    tags=["local"],
    triggers=[r"\b(open|take me to|go to)\b.{0,20}\bfolder\b",
              r"^\s*open my (downloads|desktop|documents|pictures|music|videos)\b"],
)
def open_folder(name: str = "", **_) -> Result:
    home = Path.home()
    known = {"downloads": home / "Downloads", "desktop": home / "Desktop",
             "documents": home / "Documents", "pictures": home / "Pictures",
             "music": home / "Music", "videos": home / "Videos", "home": home}
    key = next((k for k in known if k in (name or "").lower()), None)
    path = known.get(key) if key else (Path(name).expanduser() if name else None)
    if not path or not path.exists():
        return Result.fail(f"No folder for “{name}”.",
                           "Known: " + ", ".join(known))
    _launch(str(path))
    return Result(text=f"Opened {path}")


# ------------------------------------------------------- search in a browser
# Where each browser keeps its executable, relative to the usual roots. Brave
# installs per user into LOCALAPPDATA by default, so Program Files alone misses
# it — which is how "open brave" fell through to the Start Menu fuzzy match.
BROWSERS = {
    "brave": ("BraveSoftware/Brave-Browser/Application/brave.exe",
              "https://search.brave.com/search?q="),
    "chrome": ("Google/Chrome/Application/chrome.exe",
               "https://www.google.com/search?q="),
    "edge": ("Microsoft/Edge/Application/msedge.exe",
             "https://www.bing.com/search?q="),
    "firefox": ("Mozilla Firefox/firefox.exe",
                "https://duckduckgo.com/?q="),
    "opera": ("Programs/Opera/opera.exe", "https://www.google.com/search?q="),
    "vivaldi": ("Vivaldi/Application/vivaldi.exe",
                "https://www.google.com/search?q="),
}
_BROWSER_WORD = "|".join(list(BROWSERS) + ["microsoft edge", "google chrome",
                                           "the browser", "my browser",
                                           "browser"])
_SEARCH_WORDS = (r"(?:search(?: for)?|look(?: up| for)?|find|google|show me|"
                 r"check(?: out)?)")


def _browser_slots(text: str) -> dict:
    """"open brave and look for the best new mobiles" ->
    browser=brave, query="the best new mobiles"."""
    low = text.lower()
    found = re.search(rf"\b({_BROWSER_WORD})\b", low)
    name = found.group(1) if found else ""
    name = {"microsoft edge": "edge", "google chrome": "chrome"}.get(name, name)
    if name not in BROWSERS:
        name = ""
    query = ""
    m = re.search(rf"\b{_SEARCH_WORDS}\s+(.+)$", low)
    if m:
        query = m.group(1)
        # "... in brave" / "... on chrome" at the end is the browser, not the query
        query = re.sub(rf"\s+(?:in|on|using|with)\s+(?:{_BROWSER_WORD})\b.*$",
                       "", query)
    return {"browser": name, "query": query.strip(" .?!")}


def _browser_exe(name: str) -> str | None:
    rel = BROWSERS.get(name, ("", ""))[0]
    if not rel:
        return None
    for key in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(key, "")
        if root and (Path(root) / rel).exists():
            return str(Path(root) / rel)
    exe = Path(rel).name
    from shutil import which
    return which(exe) or which(exe.removesuffix(".exe"))


@skill(
    "search_in_browser",
    "Open a browser the user names, on screen, and search for something in it",
    ["open brave and search for cheap flights",
     "open chrome and look for the best new phones",
     "search for laptops in edge", "look up the weather in firefox",
     "open my browser and find concert tickets",
     "google best headphones in chrome"],
    slots=_browser_slots, tags=["web", "local", "compound"],
    # Beats `open_app`, which otherwise takes "open brave and look for X" as
    # an app called "brave and look for X", and the agent's hidden `browse`
    # tool, which renders off screen when the user wanted to see the window.
    triggers=[rf"\b({_BROWSER_WORD})\b.*\b{_SEARCH_WORDS}\b",
              rf"\b{_SEARCH_WORDS}\b.*\b(in|on|using|with)\s+({_BROWSER_WORD})\b"],
)
def search_in_browser(browser: str = "", query: str = "", **_) -> Result:
    name = (browser or "").strip().lower()
    query = (query or "").strip()
    engine = BROWSERS.get(name, ("", "https://www.google.com/search?q="))[1]
    url = engine + quote_plus(query) if query else engine.split("/search")[0]

    exe = _browser_exe(name) if name else None
    if name and not exe:
        found = _find_app(name)
        if found and sys.platform == "win32":
            # A browser from the Start list, launched with the search URL.
            label, app_id = found
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _open_url(url)
            return Result(text=f"Opened {label.title()} and searched for “{query}”."
                          if query else f"Opened {label.title()}.")
        _open_url(url)
        return Result(text=f"I could not find {name}, so I searched in your "
                           f"default browser instead.", detail=url)
    try:
        if exe:
            subprocess.Popen([exe, url])
        else:
            webbrowser.open(url)
    except OSError as exc:
        return Result.fail(f"Couldn't start {name or 'the browser'}.", str(exc))
    shown = name.title() if name else "your browser"
    return Result(text=f"Opened {shown} and searched for “{query}”."
                  if query else f"Opened {shown}.", detail=url)
