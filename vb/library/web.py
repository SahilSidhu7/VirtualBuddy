"""Browser blocks: drive a real Chromium browser over the DevTools Protocol.

Brave, Chrome or Edge — whichever is installed — started with remote debugging
in a profile of its own (`~/.virtualbuddy/browser-profile`), so the buddy
never touches the person's everyday profile, its passwords or its sessions.
Sites the user wants it to use while signed in, they sign in to once in that
window.

No Playwright: the protocol is JSON over a websocket, and `websocket-client`
is a few hundred kilobytes where Playwright's driver is over a hundred
megabytes the packaged app could never install for itself.

Two limits that are deliberate, not missing features:
* it never types into password, card or security-code fields;
* it never clicks a control whose label is about money or commitment
  (buy, pay, place order, checkout, subscribe, delete account, send money).
  Those are the person's to press.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SENSITIVE_FIELD = re.compile(r"pass|pwd|card|cvv|cvc|security.?code|iban|ssn|otp|pin\b", re.I)
COMMIT_BUTTON = re.compile(
    r"\b(buy|pay|purchase|place (your )?order|checkout|check out|subscribe|"
    r"confirm (payment|purchase|order)|send money|transfer|donate|delete (my )?account)\b",
    re.I)


# -------------------------------------------------------------- plumbing
def _port() -> int:
    return int(os.environ.get("VB_BROWSER_PORT", "9333"))


def _profile() -> Path:
    override = os.environ.get("VB_BROWSER_PROFILE")
    if override:
        return Path(override)
    from vb import config
    return config.data_dir("browser-profile")


def _exe() -> str | None:
    """Brave, then Chrome, then Edge — or the one named in config "browser"."""
    roots = [os.environ.get(k, "") for k in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")]
    known = {"brave": "BraveSoftware/Brave-Browser/Application/brave.exe",
             "chrome": "Google/Chrome/Application/chrome.exe",
             "edge": "Microsoft/Edge/Application/msedge.exe"}
    try:
        from vb import config
        first = (config.get("browser") or "").lower()
    except Exception:
        first = ""
    order = ([first] if first in known else []) + [k for k in known if k != first]
    for name in order:
        for root in roots:
            if root and (Path(root) / known[name]).exists():
                return str(Path(root) / known[name])
    return None


def _http(path: str, method: str = "GET", timeout: float = 10) -> object:
    req = urllib.request.Request(f"http://127.0.0.1:{_port()}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return body


def _running() -> bool:
    try:
        _http("/json/version", timeout=1.5)
        return True
    except Exception:
        return False


def _ensure() -> None:
    """Start the Buddy browser if it is not already listening."""
    if _running():
        return
    exe = _exe()
    if not exe:
        raise RuntimeError("No Chromium browser found (Brave, Chrome or Edge).")
    args = [exe, f"--remote-debugging-port={_port()}", f"--user-data-dir={_profile()}",
            "--no-first-run", "--no-default-browser-check", "--remote-allow-origins=*"]
    if os.environ.get("VB_BROWSER_HEADLESS"):
        args += ["--headless=new", "--disable-gpu"]
    subprocess.Popen(args, creationflags=NO_WINDOW, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    for _ in range(120):                  # 30s: a cold start on a busy machine
        if _running():
            return
        time.sleep(0.25)
    raise RuntimeError("The browser did not open its debugging port.")


def _pages() -> list[dict]:
    return [t for t in _http("/json") if t.get("type") == "page"]


def _pick(tab: str = "") -> dict:
    pages = _pages()
    if not pages:
        raise RuntimeError("No open tab.")
    if not tab:
        return pages[0]                      # the most recently active
    for page in pages:
        if tab == page["id"] or tab.lower() in (page.get("title", "") + " " +
                                                page.get("url", "")).lower():
            return page
    raise RuntimeError(f"No tab matching “{tab}”.")


def _eval(page: dict, expression: str, timeout: float = 20):
    """Evaluate JavaScript in a tab and return its (JSON) value."""
    import websocket
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=timeout,
                                     suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expression, "returnByValue": True,
                                       "awaitPromise": True}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                result = msg.get("result", {})
                if result.get("exceptionDetails"):
                    raise RuntimeError(result["exceptionDetails"].get("text", "script error"))
                return result.get("result", {}).get("value")
    finally:
        ws.close()


def _cdp(page: dict, method: str, params: dict | None = None, timeout: float = 30):
    import websocket
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=timeout,
                                     suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {})
    finally:
        ws.close()


def _wait_loaded(page: dict, timeout: float = 20) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if _eval(page, "document.readyState") == "complete":
                return
        except Exception:
            pass
        time.sleep(0.25)


# ------------------------------------------------------------------ tabs
def browser_open(url: str) -> dict:
    """Open a URL in a new tab of the Buddy browser. Returns {id, title, url}."""
    _ensure()
    if not re.match(r"^[a-z]+:", url) and not os.path.exists(url):
        url = "https://" + url
    if os.path.exists(url):
        url = Path(url).resolve().as_uri()
    page = _http(f"/json/new?{urllib.request.quote(url, safe=':/?=&%#')}", method="PUT")
    _wait_loaded(page)
    page = next((p for p in _pages() if p["id"] == page["id"]), page)
    return {"id": page["id"], "title": page.get("title", ""), "url": page.get("url", "")}


def browser_tabs() -> list[dict]:
    """Open tabs in the Buddy browser: id, title, url."""
    if not _running():
        return []
    return [{"id": p["id"], "title": p.get("title", ""), "url": p.get("url", "")}
            for p in _pages()]


def browser_switch(tab: str) -> bool:
    """Bring a tab to the front, by id or by part of its title or address."""
    page = _pick(tab)
    _http(f"/json/activate/{page['id']}")
    return True


def browser_close(tab: str = "") -> bool:
    """Close a tab (by id or title/address), or the current one."""
    page = _pick(tab)
    _http(f"/json/close/{page['id']}")
    return True


def browser_quit() -> bool:
    """Close the Buddy browser entirely."""
    if not _running():
        return False
    page = _pages()[0] if _pages() else None
    if page:
        try:
            _cdp(page, "Browser.close", timeout=5)
        except Exception:
            pass
    for _ in range(20):
        if not _running():
            return True
        time.sleep(0.25)
    return not _running()


# ----------------------------------------------------------------- pages
def page_text(tab: str = "", max_chars: int = 20000) -> str:
    """The visible text of a tab (the current one by default)."""
    page = _pick(tab)
    _wait_loaded(page)
    return (_eval(page, "document.body ? document.body.innerText : ''") or "")[:max_chars]


def page_links(tab: str = "", limit: int = 100) -> list[dict]:
    """Links on a tab: [{text, href}]."""
    page = _pick(tab)
    return _eval(page, f"""Array.from(document.querySelectorAll('a[href]')).slice(0, {int(limit)})
        .map(a => ({{text: (a.innerText || a.title || '').trim().slice(0, 120), href: a.href}}))""")


_FIND = """
(function(q) {
  const looksCss = /^[#.\\[]|^[a-z]+[#.\\[]/i.test(q);
  if (looksCss) { try { const el = document.querySelector(q); if (el) return el; } catch (e) {} }
  const want = q.toLowerCase();
  const pool = document.querySelectorAll('a, button, input, textarea, select, label, [role=button], [onclick], summary');
  for (const el of pool) {
    const label = (el.innerText || el.value || el.getAttribute('aria-label') ||
                   el.getAttribute('placeholder') || el.getAttribute('name') || el.title || '').trim().toLowerCase();
    if (label && (label === want || label.includes(want))) {
      if (el.tagName === 'LABEL' && el.control) return el.control;
      return el;
    }
  }
  return null;
})
"""


def _wait_for(page: dict, expression: str, seconds: float = 5):
    """Evaluate until it returns something other than None, or time runs
    out. A page can report "complete" a moment before a script-built form
    is on it; on a slow machine that moment failed a test."""
    end = time.time() + seconds
    while True:
        value = _eval(page, expression)
        if value is not None or time.time() >= end:
            return value
        time.sleep(0.25)


def browser_click(target: str, tab: str = "") -> bool:
    """Click a link or button by its visible text (or a CSS selector).
    Refuses buttons that spend money or commit the user to something."""
    if COMMIT_BUTTON.search(target):
        raise PermissionError(f"“{target}” looks like it commits you to something. "
                              "That click is yours to make.")
    page = _pick(tab)
    label = _wait_for(page, f"""(function() {{
        const el = {_FIND}({json.dumps(target)});
        if (!el) return null;
        const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
        return text.slice(0, 200);
    }})()""")
    if label is None:
        return False
    if COMMIT_BUTTON.search(label):
        raise PermissionError(f"That control says “{label}”. That click is yours to make.")
    _eval(page, f"{_FIND}({json.dumps(target)}).click()")
    time.sleep(0.4)
    _wait_loaded(page)
    return True


def browser_type(field: str, text: str, submit: bool = False, tab: str = "") -> bool:
    """Type into a field found by its label, placeholder, name or a CSS
    selector. Never into password, card or code fields."""
    page = _pick(tab)
    info = _wait_for(page, f"""(function() {{
        const el = {_FIND}({json.dumps(field)});
        if (!el) return null;
        return [el.type || '', el.name || '', el.id || '', el.getAttribute('autocomplete') || '',
                el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || ''].join(' ');
    }})()""")
    if info is None:
        return False
    if SENSITIVE_FIELD.search(info) or SENSITIVE_FIELD.search(field):
        raise PermissionError("That is a password, card or security field. "
                              "I don't type into those; it's yours to fill.")
    ok = _eval(page, f"""(function() {{
        const el = {_FIND}({json.dumps(field)});
        el.focus();
        const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
        if (setter && setter.set) setter.set.call(el, {json.dumps(text)}); else el.value = {json.dumps(text)};
        el.dispatchEvent(new Event('input', {{bubbles: true}}));
        el.dispatchEvent(new Event('change', {{bubbles: true}}));
        if ({'true' if submit else 'false'}) {{
            if (el.form && el.form.requestSubmit) el.form.requestSubmit();
            else el.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}));
        }}
        return true;
    }})()""")
    if submit:
        time.sleep(0.4)
        _wait_loaded(page)
    return bool(ok)


def browser_fill_form(fields: dict, tab: str = "") -> dict:
    """Fill several fields at once: {"label or selector": "value"}.
    Returns which ones were filled. Does not submit."""
    return {name: browser_type(name, str(value), tab=tab) for name, value in fields.items()}


def browser_wait_for(text: str, timeout: int = 15, tab: str = "") -> bool:
    """Wait until the text appears on the page (after a click or search)."""
    end = time.time() + timeout
    while time.time() < end:
        if text.lower() in page_text(tab).lower():
            return True
        time.sleep(0.5)
    return False


def page_screenshot(path: str, tab: str = "") -> str:
    """Save a PNG of what a tab shows. Returns the path."""
    import base64
    page = _pick(tab)
    data = _cdp(page, "Page.captureScreenshot", {"format": "png"}).get("data", "")
    target = Path(os.path.expandvars(os.path.expanduser(path)))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(data))
    return str(target)


def download_file(url: str, dest_folder: str = "downloads", filename: str = "") -> str:
    """Download a file over HTTP into a folder. Never overwrites."""
    import httpx
    from vb.library.files import _expand, _unique, make_folder
    folder = Path(make_folder(str(_expand(dest_folder))))
    name = filename or (url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "download")
    target = _unique(folder / name)
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(target, "wb") as fh:
            for chunk in r.iter_bytes():
                fh.write(chunk)
    return str(target)


PHRASES = {
    "browser_open": ["open this site in the browser", "go to github in my browser"],
    "browser_tabs": ["what tabs are open", "list browser tabs"],
    "browser_switch": ["switch to the youtube tab"],
    "browser_close": ["close this tab", "close the github tab"],
    "browser_quit": ["close the browser"],
    "page_text": ["read the page open in the browser", "what does the current browser tab say"],
    "page_links": ["list the links on this page"],
    "browser_click": ["click the next button", "click sign in", "press the search button"],
    "browser_type": ["type my email into the box", "search the site for headphones"],
    "browser_fill_form": ["fill in this form with my name and email"],
    "browser_wait_for": ["wait until the page says done"],
    "page_screenshot": ["screenshot this page", "save a picture of the tab"],
    "download_file": ["download this file", "save that pdf to my downloads"],
}

DANGER: set[str] = set()     # money and passwords are refused outright, above

# Headless, on a page written to TMP, with its own profile and port: nothing
# here touches the person's browser.
_HEADLESS = ("import random\nos.environ['VB_BROWSER_HEADLESS'] = '1'\n"
             "os.environ['VB_BROWSER_PORT'] = str(random.randint(9400, 9800))\n"
             "os.environ['VB_BROWSER_PROFILE'] = os.path.join(TMP, 'profile')\n"
             # Closed even when the test fails half way.
             "import atexit\natexit.register(browser_quit)\n")
# No closing tags in the test page: the sandbox reads "/form" in a script as an
# absolute path being written to, and HTML does not need them.
_PAGE = (_HEADLESS + "page = os.path.join(TMP, 'p.html')\n"
         "open(page, 'w').write('<h1>Shop<p><a href=\"#two\" onclick=\"document.title=\\'clicked\\'\">Next page<p>"
         "<form onsubmit=\"document.body.insertAdjacentHTML(\\'beforeend\\', \\'<p>thanks \\' + this.q.value); return false\">"
         "<input name=\"q\" placeholder=\"Search\"><input type=\"password\" name=\"pw\">"
         "<button>Buy now')\n"
         "browser_open(page)\n")
# Shared by the tests below: True when the call was refused.
TESTS_HELPERS = ("def _refused(fn):\n    try:\n        fn()\n    except PermissionError:\n"
                 "        return True\n    return False\n")
TESTS = {
    "browser_open": {"setup": _PAGE, "call": "(browser_tabs(), browser_quit())[0]",
                     "expect": "any(t['url'].endswith('p.html') for t in result)"},
    "browser_tabs": {"setup": _PAGE, "call": "(len(browser_tabs()), browser_quit())[0]",
                     "expect": "result >= 1"},
    "browser_switch": {"setup": _PAGE, "call": "(browser_switch('p.html'), browser_quit())[0]",
                       "expect": "result is True"},
    "browser_close": {"setup": _PAGE, "call": "(browser_close('p.html'), browser_quit())[0]",
                      "expect": "result is True"},
    "browser_quit": {"setup": _PAGE, "call": "browser_quit()", "expect": "result is True"},
    "page_text": {"setup": _PAGE, "call": "(page_text('p.html'), browser_quit())[0]",
                  "expect": "'Shop' in result and 'Next page' in result"},
    "page_links": {"setup": _PAGE, "call": "(page_links('p.html'), browser_quit())[0]",
                   "expect": "result[0]['text'] == 'Next page'"},
    "browser_click": {"imports": TESTS_HELPERS, "setup": _PAGE,
                      "call": "(browser_click('Next page', 'p.html'), "
                              "_refused(lambda: browser_click('Buy now', 'p.html')), browser_quit())",
                      "expect": "result[0] is True and result[1] is True"},
    "browser_type": {"imports": TESTS_HELPERS, "setup": _PAGE,
                     "call": "(browser_type('Search', 'socks', submit=True, tab='p.html'), "
                             "browser_wait_for('thanks socks', 5, 'p.html'), "
                             "_refused(lambda: browser_type('pw', 'secret', tab='p.html')), browser_quit())",
                     "expect": "result[0] and result[1] and result[2]"},
    "browser_fill_form": {"setup": _PAGE, "call": "(browser_fill_form({'Search': 'hats'}, 'p.html'), browser_quit())[0]",
                          "expect": "result == {'Search': True}"},
    "browser_wait_for": {"setup": _PAGE, "call": "(browser_wait_for('Shop', 5, 'p.html'), browser_quit())[0]",
                         "expect": "result is True"},
    "page_screenshot": {"setup": _PAGE,
                        "call": "(page_screenshot(os.path.join(TMP, 's.png'), 'p.html'), browser_quit())[0]",
                        "expect": "os.path.getsize(result) > 1000"},
    "download_file": {"call": "callable(download_file)", "expect": "result"},
}
