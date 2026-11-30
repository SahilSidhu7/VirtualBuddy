"""Updating, from the chat: check, install, or change how it happens.

The same thing the sprite's menu offers, for someone who only ever uses the
command bar. Installing asks first: it closes and restarts the app.
"""
from __future__ import annotations

import re

from vb import config, progress, updater
from vb.registry import Result, skill

MODES = {"auto": "auto", "automatic": "auto", "automatically": "auto",
         "ask": "ask", "manual": "ask", "manually": "ask",
         "off": "off", "never": "off", "disable": "off", "stop": "off"}


@skill(
    "check_for_updates",
    "See whether a newer version of VirtualBuddy is out",
    ["check for updates", "is there a new version", "are you up to date",
     "what version are you"],
    triggers=[r"\b(check for|any) updates?\b", r"\bnew(er)? version\b",
              r"\bup to date\b", r"\bwhat version\b"],
)
def check_for_updates(**_) -> Result:
    if not updater.frozen():
        return Result(text=f"I'm version {updater.current()}, running from source.",
                      detail="Update with git pull.")
    progress.say("Asking GitHub for the latest release…")
    release = updater.available()
    if not release:
        if updater.last_error:
            return Result.fail("I couldn't check for updates.", updater.last_error)
        return Result(text=f"You have the latest version ({updater.current()}).")
    return Result(text=f"{release.summary()} You have {updater.current()}.",
                  detail='Say "update yourself" to install it.')


@skill(
    "update_yourself",
    "Download and install the newest version of VirtualBuddy, then restart",
    ["update yourself", "install the update", "upgrade to the latest version",
     "update virtualbuddy"],
    triggers=[r"\b(update|upgrade) (yourself|virtualbuddy|buddy|the app)\b",
              r"\binstall the (update|new version)\b"],
    danger=True,          # it closes and restarts the app
    slow=True,
)
def update_yourself(**_) -> Result:
    try:
        started, message = updater.update_now(on_progress=progress.say)
    except Exception as exc:
        return Result.fail("The update did not install.", str(exc))
    return Result(ok=True, text=message)


def _mode(text: str) -> dict:
    for word in re.findall(r"[a-z]+", text.lower()):
        if word in MODES:
            return {"mode": MODES[word]}
    return {"mode": ""}


@skill(
    "set_update_mode",
    "Choose how updates happen: automatically, ask first, or never",
    ["turn on automatic updates", "update automatically", "ask me before updating",
     "turn off updates", "stop checking for updates"],
    slots=_mode,
    triggers=[r"\b(auto(matic)?|automatically)\b.*\bupdat", r"\bupdat\w*\b.*\b(off|auto|manual)",
              r"\b(turn off|stop|disable)\b.*\bupdat"],
)
def set_update_mode(mode: str = "", **_) -> Result:
    if mode not in ("auto", "ask", "off"):
        return Result.fail("Auto, ask or off?",
                           f"Now: {config.get('update_mode') or 'ask'}.")
    config.set("update_mode", mode)
    return Result(text={"auto": "I'll install new versions on my own and restart.",
                        "ask": "I'll tell you when a new version is out and ask first.",
                        "off": "I won't check for updates. Ask me any time."}[mode])
