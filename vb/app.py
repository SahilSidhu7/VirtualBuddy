"""Desktop entry point: `python -m vb.app` (or run.py).

A hidden root Tk window owns two frameless toplevels — the sprite and the
panel — so closing the panel never kills the buddy.
"""
from __future__ import annotations

import threading
import tkinter as tk

from vb import config, llm, startup, traces
from vb.agent import Agent
from vb.registry import load_all
from vb.ui import theme as themes
from vb.ui.bar import CommandBar
from vb.ui.panel import Panel
from vb.ui.pet import Pet


def _note(text: str, detail: str = ""):
    from vb.registry import Result
    return Result(text=text, detail=detail)


class App:
    def __init__(self, root: tk.Tk | None = None):
        self.root = root or tk.Tk()
        self.root.withdraw()
        self.root.title("VirtualBuddy")

        traces.set_source("panel")
        load_all()
        from vb import forge, mcp, watcher
        mcp.warm()
        watcher.start()             # folder rules and page watches
        self.agent = Agent()

        self.pet = Pet(self.root, on_click=self.toggle_panel, on_menu=self.menu)
        self.panel = Panel(self.root, self.agent, on_state=self.pet.set_state,
                           on_avatar=self.change_avatar, on_close=self.hide_panel)
        self.panel.withdraw()
        self.visible = False
        # Click the buddy: the chat. The hotkey: a one-line command bar that
        # shows whether the command is running, done, failed or needs a yes.
        self.bar = CommandBar(self.root, self.panel, on_open_chat=self.open_chat,
                              on_close=self.hide_bar)
        self.panel.watch = self.bar.show
        self.bar_visible = False
        self._return_to = 0         # the window the hotkey was pressed over
        # New blocks from a run that worked: put the Save question in the
        # panel. If it is closed, the question waits there for next time.
        forge.on_proposal(lambda proposal: self.root.after(
            0, self._offer_save, proposal))
        # Updates: found in "ask" mode, offered in the panel; once any
        # installer is running, quit so it can replace the program.
        from vb import updater
        updater.on_started(lambda release: self.root.after(1500, self.quit))
        updater.start(lambda release: self.root.after(0, self._offer_update, release))
        from vb import hotkey
        combo = config.get("hotkey") or "alt+shift+space"
        ok, self.hotkey_note = hotkey.start(
            combo, lambda: self.root.after(0, self.toggle_bar))
        if not ok:
            self.root.after(1500, lambda: self._say_hotkey_problem())

    def _offer_update(self, release):
        from vb import updater
        self.panel.offer_update(release, lambda: updater.install_release(release))
        self.pet.set_state("talk")
        self.root.after(1500, lambda: self.pet.set_state("idle"))

    def check_updates(self):
        """The menu's "Check for updates": right now, whatever the mode."""
        from vb import updater
        self.panel.show_at(*self.pet.anchor())
        self.visible = True
        self.panel.show_working("Checking for updates…")

        def work():
            release = updater.available() if updater.frozen() else None
            self.root.after(0, done, release)

        def done(release):
            if release:
                self.panel.show_result(_note(release.summary(),
                                             "Install it with the button below."))
                self._offer_update(release)
            elif not updater.frozen():
                self.panel.show_result(_note("This copy runs from source.",
                                             "Update it with git pull."))
            elif updater.last_error:
                # Never "you're up to date" when the check itself failed.
                note = _note("I couldn't check for updates.", updater.last_error)
                note.ok = False
                self.panel.show_result(note)
            else:
                self.panel.show_result(_note(
                    f"You have the latest version ({updater.current()})."))
        threading.Thread(target=work, daemon=True).start()

    def cycle_update_mode(self):
        order = ["ask", "auto", "off"]
        now = (config.get("update_mode") or "ask").lower()
        config.set("update_mode", order[(order.index(now) + 1) % 3 if now in order else 0])

    def _offer_save(self, proposal):
        self.panel.offer_save(proposal)
        self.pet.set_state("talk")
        self.root.after(1500, lambda: self.pet.set_state("idle"))

    # -- command bar -----------------------------------------------------
    def toggle_bar(self):
        """The hotkey: show the command bar centred and focused over any app,
        or hide it again and give focus back to where the user was."""
        from vb import hotkey
        if self.bar_visible:
            self.hide_bar()
            return
        self._return_to = hotkey.foreground()
        self.bar.show_centered()
        self.bar_visible = True

    def hide_bar(self):
        """Esc or the hotkey again. A running command keeps going; the buddy's
        animation and the chat still show it."""
        from vb import hotkey
        self.bar.hide()
        self.bar_visible = False
        if self._return_to and not self.visible:
            hotkey.restore(self._return_to)
            self._return_to = 0

    def open_chat(self):
        """From the bar: the full chat beside the buddy, where plans, answers
        and Save offers can be read and answered."""
        self.bar.hide()
        self.bar_visible = False
        self._return_to = 0
        if not self.visible:
            self.toggle_panel()
        self.panel.lift()

    def _say_hotkey_problem(self):
        self.panel.show_at(*self.pet.anchor())
        self.visible = True
        note = _note("The command bar shortcut is not working.", self.hotkey_note)
        note.ok = False             # a problem, not an answer: a red cross in the bar
        self.panel.show_result(note)

    # -- panel -----------------------------------------------------------
    def toggle_panel(self):
        if self.visible:
            self.hide_panel()
        else:
            self.panel.show_at(*self.pet.anchor())
            self.panel.refresh_footer()
            self.visible = True

    def show_panel(self):
        if not self.visible:
            self.toggle_panel()

    def hide_panel(self):
        from vb import hotkey
        self.panel.hide()
        self.visible = False
        if self._return_to:
            hotkey.restore(self._return_to)
            self._return_to = 0

    def change_avatar(self, avatar: str):
        self.pet.set_avatar(avatar)

    # -- menu ------------------------------------------------------------
    def menu(self, event):
        t = themes.get(config.get("avatar"))
        m = tk.Menu(self.root, tearoff=0, bg=t.surface, fg=t.text,
                    activebackground=t.accent, activeforeground=t.base,
                    bd=0, font=(t.font, 9))
        m.add_command(label="Open panel", command=self.toggle_panel)
        combo = (config.get("hotkey") or "alt+shift+space").title()
        m.add_command(label=f"Command bar ({combo})", command=self.toggle_bar)
        m.add_command(label="New chat", command=lambda: (self.panel.new_chat(),
                                                         self.show_panel()))
        m.add_command(label="Chats…", command=lambda: (self.show_panel(),
                                                       self.panel.open_chats()))
        m.add_command(label="Working folder…", command=self.panel._pick_folder)
        mode = config.get("mode")
        m.add_command(label=f"Mode: {mode}  (switch)",
                      command=self.panel._toggle_mode)
        m.add_separator()
        for key in themes.ORDER:
            label = ("● " if key == config.get("avatar") else "   ") + themes.get(key).label
            m.add_command(label=label, command=lambda k=key: self.pick_avatar(k))
        m.add_separator()
        if startup.supported():
            on = startup.enabled()
            m.add_command(label=("● " if on else "   ") + "Start with Windows",
                          command=self.toggle_startup)
        m.add_command(label="Check for updates", command=self.check_updates)
        updates = (config.get("update_mode") or "ask").lower()
        m.add_command(label=f"Updates: {updates}  (switch)",
                      command=self.cycle_update_mode)
        m.add_command(label=llm.status()["message"][:60], state="disabled")
        m.add_separator()
        m.add_command(label="Quit", command=self.quit)
        m.tk_popup(event.x_root, event.y_root)

    def pick_avatar(self, key: str):
        config.set("avatar", key)
        self.pet.set_avatar(key)
        self.panel.restyle(themes.get(key))
        self.bar.restyle(themes.get(key))

    def toggle_startup(self):
        ok, message = startup.toggle()
        self.panel.show_at(*self.pet.anchor())
        self.visible = True
        self.panel.show_result(_note(message if ok else "Couldn't change that.",
                                     "" if ok else message))

    # -- lifecycle -------------------------------------------------------
    def quit(self):
        from vb import hotkey
        hotkey.stop()
        self.root.quit()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main() -> int:
    """Check the API behind a progress bar, then bring the buddy out."""
    from vb.ui.splash import Splash

    root = tk.Tk()
    root.withdraw()
    holder: dict[str, App] = {}

    def start(model_ready: bool = True):
        app = App(root)
        holder["app"] = app
        if not model_ready:
            app.panel.show_at(*app.pet.anchor())
            app.visible = True
            app.panel.show_result(_note(
                "Running without a model.",
                "Web answers will be raw page text until an NVIDIA API key is "
                f"set. Put NVIDIA_API_KEY=... in {config.HOME / '.env'} and "
                "restart me."))

    if llm.enabled() and config.get("skip_splash"):
        start()
    else:
        Splash(root, on_done=start, on_skip=lambda: start(False))

    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
