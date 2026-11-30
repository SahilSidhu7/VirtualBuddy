# PyInstaller build for the Windows app.
#
#     pyinstaller packaging/windows/virtualbuddy.spec --noconfirm
#
# One directory rather than one file: the installer hides the folder anyway, and
# a one-file build unpacks itself to a temp directory on every launch, which is
# exactly the wrong trade for something that starts with Windows.

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parents[1]

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(ROOT / "assets" / "character"), "assets/character")],
    # The skill modules are imported by name at runtime, so the analyser cannot
    # see them from the import graph alone.
    #
    # This list has to be kept in step with `vb.skills.MODULES`, and the way it
    # fails when it is not is silent: `registry.load_all` catches the
    # ImportError and moves on, so an unlisted skill is simply absent from the
    # packaged app with nothing said. agenda, browsing and seeing were added to
    # MODULES and missed here, which would have shipped a build with no
    # calendar, no browser control and no eyes.
    hiddenimports=[
        "vb.skills.claudework", "vb.claudecode", "vb.skills.forging",
        "vb.skills.seeing", "vb.skills.work", "vb.skills.updates", "vb.skills.session_skills", "vb.session",
        # The MCP servers, started as `VirtualBuddy.exe --mcp <name>`.
        "vb.mcpserver", "vb.servers", "vb.servers.__main__",
        "vb.servers.agenda", "vb.servers.apps", "vb.servers.browsing",
        "vb.servers.filework", "vb.servers.pcgraph", "vb.servers.procs",
        "vb.servers.todo", "vb.servers.websearch", "vb.servers.library",
        # The block library, importable as `vblib` from the agent's scripts.
        "vblib", "vb.library", "vb.library.files", "vb.library.system",
        "vb.library.web", "vb.library.automation", "vb.forge", "vb.watcher",
        # What the blocks import lazily: documents, volume, the browser socket.
        "pypdf", "docx", "openpyxl", "pptx", "pycaw", "pycaw.pycaw", "comtypes",
        "websocket", "winreg", "vb.projects", "vb.embed",
        "vb.planner", "vb.progress", "vb.ui.splash", "vb.hotkey", "vb.updater",
        # Reached only through function-level imports, and cheap insurance
        # against the analyser missing one: an absent module here is another
        # silent loss of a whole feature rather than a build error.
        "vb.chat", "vb.executors", "vb.mcp", "vb.run_once", "vb.schedule",
        "vb.vision", "vb.provider", "vb.forge",
        # The screenshot grabber, imported inside `vision.screenshot`.
        "PIL.ImageGrab", "PIL.ImageTk", "PIL._tkinter_finder",
        # The packaged app has no python.exe: scripts the agent writes, and
        # the tools it forges, run inside this interpreter via `--py` (see
        # run.py). They can only import what was frozen in, so the standard
        # library modules such scripts reach for are listed here even though
        # nothing in VirtualBuddy itself imports them.
        "csv", "sqlite3", "zipfile", "tarfile", "gzip", "glob", "fnmatch",
        "statistics", "hashlib", "datetime", "calendar", "collections",
        "itertools", "functools", "operator", "heapq", "bisect", "shutil",
        "platform", "decimal", "fractions", "math", "random", "uuid",
        "difflib", "textwrap", "pprint", "html", "html.parser",
        "xml.etree.ElementTree", "urllib.request", "urllib.parse",
        "configparser", "tomllib", "getpass", "locale", "string", "struct",
        "base64", "mimetypes", "socket", "ssl", "email", "concurrent.futures",
        "psutil", "send2trash", "runpy",
    ],
    hookspath=[],
    runtime_hooks=[],
    # Optional at runtime and downloaded on demand; bundling them would triple
    # the installer for features most people never turn on.
    #
    # torch and friends are here because they are installed on some build
    # machines and the analyser follows them through optional imports in other
    # libraries. Nothing in VirtualBuddy imports torch: verified with
    # `import vb.app; 'torch' in sys.modules` -> False. Leaving it in added
    # gigabytes and roughly an hour to the build.
    excludes=["torch", "torchvision", "torchaudio", "transformers",
              "sentence_transformers", "tensorflow", "jax", "triton",
              "sklearn", "scipy", "pandas",
              # Reached through optional imports in the extraction stack, and
              # 40MB between them. selftest exercises extraction, so a wrong
              # guess here fails the build rather than shipping.
              "babel", "pytz", "pythonnet", "clr", "Pythonwin", "win32com",
              "playwright", "vosk", "sounddevice", "matplotlib",
              "pytest", "IPython", "notebook", "pygments"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="VirtualBuddy",
    debug=False,
    strip=False,
    upx=False,
    console=False,                       # no console window at login
    icon=str(ROOT / "packaging" / "windows" / "virtualbuddy.ico"),
    version=str(ROOT / "packaging" / "windows" / "version.txt"),
)

coll = COLLECT(
    exe, a.binaries, a.datas,
    strip=False, upx=False, name="VirtualBuddy",
)
