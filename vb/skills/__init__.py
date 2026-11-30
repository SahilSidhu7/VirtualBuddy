"""Skill modules that stay in the core process.

Everything the buddy *does* to files, the system and the web lives in MCP
servers under `vb/servers/`. What is left here needs the core itself: the
forge writes into the core's registry, `seeing` and `claudework` hand off to
things the core owns, and `work` reads the core's memory.

MODULES is a fallback for the packaged app: PyInstaller freezes the package, and
directory scanning cannot be relied on to find modules that nothing imports by
name. Add new skill modules here as well as dropping the file in.
"""

MODULES = (
    "claudework",
    "forging",
    "seeing",
    "session_skills",
    "updates",
    "work",
)
