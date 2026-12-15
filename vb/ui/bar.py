"""The command bar: one line to type a command, from any app, via the hotkey.

The chat panel is for conversations; the bar is for "do this now". It does not
run anything itself. A command goes through the panel, so the chat keeps the
whole history and every approval, plan and Save offer works the same way. The
panel reports what it is doing (`Panel.watch`), and the bar shows it:

* a sign drawn on a canvas: a spinning arc while working, a check when done,
  a cross when it failed, a "?" when it is waiting for the user;
* one status line: the current step, then the answer's first line;
* a clock while it runs, so a slow skill still looks alive.

Drawn rather than typed: emoji and symbol glyphs depend on fonts that Tk on
Windows does not always fall back to.
"""
from __future__ import annotations

import re
import time
import tkinter as tk

from vb import config
from vb.ui import theme as themes
from vb.ui.theme import Theme
from vb.ui.widgets import drag_by, font

WIDTH = 640
SIGN = 22
HINT = "Enter to run · Esc to close · click the buddy for the chat"


def _first_line(text: str, limit: int = 140) -> str:
    # A status line is plain text: no **bold**, `code` or # headings.
    text = re.sub(r"\*\*|__|`|^#+\s*", "", text or "", flags=re.M)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    line = lines[0] if lines else ""
    # "6 groups:" says nothing on its own; carry on with what it introduces.
    if line.endswith(":") and len(lines) > 1:
        line = f"{line} {lines[1]}" + (f" (+{len(lines) - 2} more)" if len(lines) > 2 else "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


class CommandBar(tk.Toplevel):
    def __init__(self, master: tk.Tk, panel, *, on_open_chat, on_close):
        super().__init__(master)
        self.panel = panel
        self.on_open_chat = on_open_chat
        self.on_close = on_close
        self.theme: Theme = themes.get(config.get("avatar"))
        self.state = "idle"          # idle | busy | wait | done | fail | offer
        self._angle = 0
        self._spin_job = None
        self._clock_job = None
        self._started: float | None = None
        self._history: list[str] = []
        self._history_at = 0

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self._build()
        self.withdraw()

    # -- construction ----------------------------------------------------
    def _build(self):
        t = self.theme
        self.configure(bg=t.base, highlightthickness=1, highlightbackground=t.line)
        self.row = tk.Frame(self, bg=t.base)
        self.row.pack(fill="x", padx=14, pady=(12, 4))
        self.sign = tk.Canvas(self.row, width=SIGN, height=SIGN, bg=t.base,
                              highlightthickness=0, bd=0)
        self.sign.pack(side="left", padx=(0, 10))
        self.entry = tk.Entry(self.row, bg=t.surface_hi, fg=t.text, bd=0,
                              insertbackground=t.accent, relief="flat",
                              font=font(t, 13), highlightthickness=1,
                              highlightbackground=t.line, highlightcolor=t.accent)
        self.entry.pack(side="left", fill="x", expand=True, ipady=6, ipadx=8)
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<Escape>", lambda _e: self.on_close())
        self.entry.bind("<Up>", lambda _e: self._recall(-1))
        self.entry.bind("<Down>", lambda _e: self._recall(1))

        self.status = tk.Frame(self, bg=t.base)
        self.status.pack(fill="x", padx=14, pady=(2, 10))
        self.chat_link = tk.Label(self.status, text="Open chat", bg=t.base,
                                  fg=t.accent, font=font(t, 9, "underline"),
                                  cursor="hand2")
        self.chat_link.pack(side="right")
        self.chat_link.bind("<Button-1>", lambda _e: self.on_open_chat())
        self.clock = tk.Label(self.status, text="", bg=t.base, fg=t.text_faint,
                              font=font(t, 9))
        self.clock.pack(side="right", padx=(8, 10))
        self.line = tk.Label(self.status, text=HINT, bg=t.base, fg=t.text_dim,
                             font=font(t, 10), anchor="w", justify="left",
                             wraplength=WIDTH - 200)
        self.line.pack(side="left", fill="x", expand=True)
        drag_by(self.status, self)
        drag_by(self.line, self)
        self._draw_sign()

    def restyle(self, t: Theme):
        self.theme = t
        for child in self.winfo_children():
            child.destroy()
        self._build()
        self.show(self.state, self.line.cget("text"))

    # -- the sign ----------------------------------------------------------
    def _draw_sign(self):
        t, c, s = self.theme, self.sign, SIGN
        c.delete("all")
        if self.state == "busy":
            c.create_oval(2, 2, s - 2, s - 2, outline=t.line, width=3)
            c.create_arc(2, 2, s - 2, s - 2, start=self._angle, extent=100,
                         style="arc", outline=t.accent, width=3)
        elif self.state == "done":
            c.create_oval(1, 1, s - 1, s - 1, fill=t.good, outline=t.good)
            c.create_line(6, 11, 10, 15, 16, 7, fill=t.base, width=3,
                          capstyle="round", joinstyle="round")
        elif self.state == "fail":
            c.create_oval(1, 1, s - 1, s - 1, fill=t.bad, outline=t.bad)
            c.create_line(7, 7, 15, 15, fill=t.base, width=3, capstyle="round")
            c.create_line(15, 7, 7, 15, fill=t.base, width=3, capstyle="round")
        elif self.state in ("wait", "offer"):
            c.create_oval(1, 1, s - 1, s - 1, outline=t.accent, width=2)
            c.create_text(s / 2, s / 2, text="?", fill=t.accent,
                          font=font(t, 11, "bold"))
        else:
            c.create_oval(7, 7, s - 7, s - 7, fill=t.accent, outline=t.accent)

    def _spin(self):
        self._angle = (self._angle - 30) % 360
        self._draw_sign()
        self._spin_job = self.after(80, self._spin)

    def _tick(self):
        if self._started is None:
            return
        self.clock.configure(text=f"{time.monotonic() - self._started:.0f}s")
        self._clock_job = self.after(1000, self._tick)

    def _stop_timers(self):
        for job in (self._spin_job, self._clock_job):
            if job:
                self.after_cancel(job)
        self._spin_job = self._clock_job = None

    # -- status, fed by Panel.watch -----------------------------------------
    def show(self, kind: str, text: str = ""):
        """kind: busy (started), step (progress), wait (needs the user),
        offer (a question waiting in the chat), done, fail."""
        t = self.theme
        if kind == "step":
            if self.state == "busy" and text:
                self.line.configure(text=_first_line(text), fg=t.text)
                self._fit()
            return
        was_busy = self.state == "busy"
        self.state = kind
        self._stop_timers()
        if kind == "busy":
            if not was_busy or self._started is None:
                self._started = time.monotonic()
            self.line.configure(text=_first_line(text) or "Working…", fg=t.text)
            self._tick()
            self._spin()
            self._fit()
            return
        took = time.monotonic() - self._started if self._started else None
        self._started = None
        if kind == "done":
            self.line.configure(text="Done: " + (_first_line(text) or "finished."),
                                fg=t.text)
            self.clock.configure(text=f"{took:.0f}s" if took is not None else "")
        elif kind == "fail":
            self.line.configure(text="Didn't work: " + (_first_line(text) or "see chat."),
                                fg=t.bad)
            self.clock.configure(text=f"{took:.0f}s" if took is not None else "")
        elif kind == "wait":
            self.line.configure(text=_first_line(text, 120), fg=t.accent)
            self.clock.configure(text="")
        elif kind == "offer":
            self.line.configure(text=_first_line(text, 120) + "  Open chat to choose.",
                                fg=t.accent)
        else:
            self.line.configure(text=text or HINT, fg=t.text_dim)
            self.clock.configure(text="")
        self._draw_sign()
        self._fit()

    def _fit(self):
        """Grow or shrink to the status line: a wrapped answer must not be cut."""
        if not self.winfo_viewable():
            return
        self.update_idletasks()
        self.geometry(f"{WIDTH}x{self.winfo_reqheight()}")

    # -- input -------------------------------------------------------------
    def _on_return(self, _event):
        text = self.entry.get().strip()
        if not text:
            # Empty Enter answers the question the bar is showing.
            if self.state == "wait" and self.panel.turn and not self.panel._busy:
                self.panel.run_pending()
            elif self.state in ("wait", "offer", "done", "fail"):
                self.on_open_chat()
            return "break"
        if self.panel._busy:
            self.show("wait", "Still working on the last command. "
                              "It keeps going if you close this.")
            return "break"
        if not self._history or self._history[-1] != text:
            self._history.append(text)
        self._history_at = len(self._history)
        self.entry.delete(0, "end")
        self.panel._set_input(text)
        self.panel.submit()
        return "break"

    def _recall(self, step: int):
        if not self._history:
            return "break"
        self._history_at = max(0, min(len(self._history), self._history_at + step))
        self.entry.delete(0, "end")
        if self._history_at < len(self._history):
            self.entry.insert(0, self._history[self._history_at])
        return "break"

    # -- window ----------------------------------------------------------
    def show_centered(self):
        """Top-centre of the screen the mouse is on, with the keyboard."""
        from vb import hotkey
        self.update_idletasks()
        area = hotkey.work_area() or (0, 0, self.winfo_screenwidth(),
                                      self.winfo_screenheight())
        left, top, right, bottom = area
        x = left + (right - left - WIDTH) // 2
        y = top + int((bottom - top) * 0.18)
        self.geometry(f"{WIDTH}x{self.winfo_reqheight()}{x:+d}{y:+d}")
        self.deiconify()
        hotkey.focus(self)
        self.entry.focus_force()
        self.entry.select_range(0, "end")

    def hide(self):
        self.withdraw()
