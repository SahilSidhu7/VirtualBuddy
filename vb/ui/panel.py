"""The command panel: a small chat window for the agent.

Top to bottom: header (chat title, chats, new chat), input, an optional
proposal strip, the transcript, the judge/offer strips, and the footer
(working folder, approvals, tokens, model, resize grip).

The transcript is the open chat. It is never wiped between requests; the
live part of a running request (title, step line, clock) is tagged "live"
and replaced by the answer when it lands. Work happens on worker threads so
the sprite keeps animating while a page is being scraped.
"""
from __future__ import annotations

import difflib
import re
import threading
import time
import tkinter as tk
from pathlib import Path

from vb import config, llm
from vb.agent import Agent, Turn
from vb.ui import theme as themes
from vb.ui.theme import Theme
from vb.ui.widgets import Button, Meter, drag_by, font

MIN_W, MIN_H = 420, 460
DEFAULT_SIZE = (460, 600)
PAD = 14
PROP_TEXT_W = 178      # panel width minus the meter and the two buttons

MD_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
MD_HEADING = re.compile(r"^#{1,6}\s*")

SLASH_HELP = ("/new  new chat · /chats  list chats · /folder  pick working folder · "
              "/approvals  cycle · /tokens  usage · /export  save chat as .md · "
              "/stop  stop the task")


def panel_size() -> tuple[int, int]:
    try:
        w, h = config.get("panel_size") or DEFAULT_SIZE
        return max(MIN_W, int(w)), max(MIN_H, int(h))
    except (TypeError, ValueError):
        return DEFAULT_SIZE


def _ellipsis(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _note(text: str, detail: str = ""):
    from vb.registry import Result
    return Result(text=text, detail=detail)


def _request_tokens() -> int:
    from vb import usage
    return usage.request()["total"]


def _short_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class Panel(tk.Toplevel):
    def __init__(self, master: tk.Tk, agent: Agent, *, on_state=None,
                 on_avatar=None, on_close=None):
        super().__init__(master)
        self.agent = agent
        self.on_state = on_state or (lambda _s: None)
        self.on_avatar = on_avatar or (lambda _a: None)
        self.on_close = on_close or self.hide
        self.theme: Theme = themes.get(config.get("avatar"))
        self.turn: Turn | None = None
        self._busy = False
        self._started: float | None = None
        self._clock_job = None
        self._steps: list[str] = []
        self._history: list[str] = []
        self._history_at = 0
        self._answer_no = 0
        self._chats_win = None
        # Whoever wants to know what the panel is doing (the command bar):
        # called with (kind, text), kind in busy/step/wait/offer/done/fail.
        self.watch = lambda _kind, _text="": None

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=self.theme.base, highlightthickness=1,
                       highlightbackground=self.theme.line)
        w, h = panel_size()
        self.geometry(f"{w}x{h}")
        # Without this the toplevel grows to whatever its widest child asks for,
        # and the right-hand buttons end up outside the visible window.
        self.pack_propagate(False)

        self._build()
        self.bind("<Escape>", lambda _e: self.on_close())
        self.load_chat()

    # -- construction ----------------------------------------------------
    def _build(self):
        t = self.theme
        self.header = tk.Frame(self, bg=t.base, height=40)
        self.header.pack(side="top", fill="x", padx=PAD, pady=(PAD - 4, 4))
        self.header.pack_propagate(False)
        drag_by(self.header, self)

        self.chats_btn = Button(self.header, "☰", self.open_chats, t,
                                width=30, height=26, size=10)
        self.chats_btn.pack(side="left", padx=(0, 6))
        self.title_lbl = tk.Label(self.header, text="VirtualBuddy", bg=t.base,
                                  fg=t.text, font=font(t, 11, "bold"), anchor="w")
        self.title_lbl.pack(side="left", fill="x", expand=True)
        drag_by(self.title_lbl, self)

        self.mode_btn = Button(self.header, self._mode_label(), self._toggle_mode,
                               t, width=70, height=26, size=9)
        self.mode_btn.pack(side="right")
        self.avatar_btn = Button(self.header, t.label, self._cycle_avatar, t,
                                 width=58, height=26, size=9)
        self.avatar_btn.pack(side="right", padx=(0, 6))
        self.new_btn = Button(self.header, "+ New", self.new_chat, t,
                              width=54, height=26, size=9)
        self.new_btn.pack(side="right", padx=(0, 6))

        # Footer first, packed to the bottom: packed after the transcript it
        # got whatever height was left, which with a 24-line Text was none.
        self.footbar = tk.Frame(self, bg=t.base)
        self.footbar.pack(side="bottom", fill="x", padx=PAD, pady=(2, 8))
        self.grip = tk.Label(self.footbar, text="◢", bg=t.base, fg=t.text_faint,
                             font=font(t, 9), cursor="size_nw_se")
        self.grip.pack(side="right", padx=(6, 0))
        self.grip.bind("<ButtonPress-1>", self._grip_start)
        self.grip.bind("<B1-Motion>", self._grip_move)
        self.grip.bind("<ButtonRelease-1>", self._grip_end)
        self.dir_chip = tk.Label(self.footbar, text="", bg=t.surface, fg=t.text,
                                 font=font(t, 9), padx=6, pady=1, cursor="hand2")
        self.dir_chip.pack(side="left")
        self.dir_chip.bind("<Button-1>", lambda _e: self._pick_folder())
        self.dir_chip.bind("<Button-3>", lambda _e: self._clear_folder())
        self.ask_chip = tk.Label(self.footbar, text="", bg=t.surface, fg=t.text,
                                 font=font(t, 9), padx=6, pady=1, cursor="hand2")
        self.ask_chip.pack(side="left", padx=(6, 0))
        self.ask_chip.bind("<Button-1>", lambda _e: self._cycle_approvals())
        self.tok_chip = tk.Label(self.footbar, text="", bg=t.base, fg=t.text_faint,
                                 font=font(t, 9), padx=4)
        self.tok_chip.pack(side="left", padx=(6, 0))
        self.foot = tk.Label(self.footbar, text="", bg=t.base, fg=t.text_faint,
                             font=font(t, 9), anchor="e")
        self.foot.pack(side="right", fill="x", expand=True)

        # input well: several lines, Enter sends, Shift+Enter is a new line
        self.well = tk.Frame(self, bg=t.surface_hi, highlightthickness=1,
                             highlightbackground=t.line, highlightcolor=t.accent)
        self.well.pack(side="top", fill="x", padx=PAD)
        self.prompt_mark = tk.Label(self.well, text="›", bg=t.surface_hi,
                                    fg=t.accent, font=(t.mono, 13))
        self.prompt_mark.pack(side="left", anchor="n", padx=(10, 4), pady=(6, 0))
        self.send_btn = Button(self.well, "Ask", self._send_or_stop, t, primary=True,
                               width=58, height=26, size=9)
        self.send_btn.pack(side="right", anchor="n", padx=6, pady=6)
        self.entry = tk.Text(self.well, bg=t.surface_hi, fg=t.text, bd=0, height=1,
                             wrap="word", insertbackground=t.accent, font=font(t, 11),
                             highlightthickness=0, padx=0, pady=9, undo=True)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<Shift-Return>", self._newline)
        self.entry.bind("<KeyRelease>", lambda _e: self._fit_entry())
        self.entry.bind("<Up>", lambda e: self._recall(-1, e))
        self.entry.bind("<Down>", lambda e: self._recall(1, e))

        # proposal strip — only visible when a match is waiting on a yes
        self.proposal = tk.Frame(self, bg=t.surface, highlightthickness=1,
                                 highlightbackground=t.line)
        self.run_btn = Button(self.proposal, "Run", self.run_pending, t,
                              primary=True, width=52, height=26, size=9)
        self.run_btn.pack(side="right", padx=(4, 8), pady=8)
        self.alt_btn = Button(self.proposal, "Other", self.next_match, t,
                              width=56, height=26, size=9)
        self.alt_btn.pack(side="right", padx=2, pady=8)
        self.meter = Meter(self.proposal, t, width=66)
        self.meter.pack(side="right", padx=(4, 6))
        text_col = tk.Frame(self.proposal, bg=t.surface, width=PROP_TEXT_W, height=36)
        text_col.pack_propagate(False)
        text_col.pack(side="left", fill="x", expand=True, padx=(10, 4), pady=6)
        self.prop_name = tk.Label(text_col, text="", bg=t.surface, fg=t.text,
                                  font=font(t, 10, "bold"), anchor="w")
        self.prop_name.pack(fill="x")
        self.prop_args = tk.Label(text_col, text="", bg=t.surface, fg=t.text_faint,
                                  font=(t.mono, 8), anchor="w")
        self.prop_args.pack(fill="x")
        self._prop_col = text_col

        # transcript
        self.body = tk.Frame(self, bg=t.base)
        self.body.pack(side="top", fill="both", expand=True, padx=PAD, pady=(8, 4))
        self.out = tk.Text(self.body, bg=t.base, fg=t.text_dim, bd=0, wrap="word",
                           font=font(t, 10), highlightthickness=0, padx=2, pady=2,
                           spacing1=2, spacing3=4, cursor="arrow", height=8)
        self.scroll = tk.Scrollbar(self.body, command=self.out.yview, width=8,
                                   troughcolor=t.base, bg=t.line, bd=0,
                                   highlightthickness=0, relief="flat")
        self.out.configure(yscrollcommand=self.scroll.set)
        self.out.pack(side="left", fill="both", expand=True)
        self.scroll.pack(side="right", fill="y")
        self._tags()

        # Was that right? Hidden until there is an answer to judge.
        self.judge = tk.Frame(self, bg=t.base)
        self.judge_lbl = tk.Label(self.judge, text="was that right?", bg=t.base,
                                  fg=t.text_faint, font=font(t, 9), anchor="w")
        self.judge_lbl.pack(side="left", padx=(2, 8))
        self.bad_btn = Button(self.judge, "No", lambda: self._judge("bad"), t,
                              width=42, height=24, size=9)
        self.bad_btn.pack(side="right", padx=(4, 2))
        self.good_btn = Button(self.judge, "Yes", lambda: self._judge("good"), t,
                               width=44, height=24, size=9)
        self.good_btn.pack(side="right", padx=2)

        # Keep what was learned? / Continue? / Install update?
        self.save_strip = tk.Frame(self, bg=t.surface, highlightthickness=1,
                                   highlightbackground=t.line)
        self.save_no = Button(self.save_strip, "Not now", self._save_no, t,
                              width=64, height=24, size=9)
        self.save_no.pack(side="right", padx=(2, 8), pady=6)
        self.save_yes = Button(self.save_strip, "Save", self._save_yes, t,
                               primary=True, width=50, height=24, size=9)
        self.save_yes.pack(side="right", padx=2, pady=6)
        self.save_lbl = tk.Label(self.save_strip, text="", bg=t.surface, fg=t.text,
                                 font=font(t, 9), anchor="w", justify="left",
                                 wraplength=panel_size()[0] - 2 * PAD - 140)
        self.save_lbl.pack(side="left", fill="x", expand=True, padx=(10, 4), pady=6)
        self._offer = None
        self.refresh_footer()

    def _tags(self):
        t = self.theme
        self.out.tag_configure("head", foreground=t.text, font=font(t, 11, "bold"),
                               spacing3=6)
        self.out.tag_configure("you", foreground=t.accent, font=font(t, 10, "bold"),
                               spacing1=10, spacing3=4)
        self.out.tag_configure("dim", foreground=t.text_faint)
        self.out.tag_configure("bad", foreground=t.bad)
        self.out.tag_configure("mono", font=(t.mono, 9), foreground=t.text_dim)
        self.out.tag_configure("path", font=(t.mono, 8), foreground=t.text_faint,
                               spacing3=6)
        self.out.tag_configure("step", foreground=t.accent, font=font(t, 10))
        self.out.tag_configure("liveclock", font=(t.mono, 9), foreground=t.text_faint)
        self.out.tag_configure("clock", font=(t.mono, 9), foreground=t.text_faint)
        self.out.tag_configure("strong", foreground=t.text, font=font(t, 10, "bold"))
        self.out.tag_configure("link", foreground=t.text_faint, font=font(t, 8),
                               underline=True)
        self.out.tag_configure("rule", foreground=t.line, font=font(t, 6))

    # -- the transcript ----------------------------------------------------
    def _write(self, text: str, tags=()):
        self.out.configure(state="normal")
        self.out.insert("end", text, tags)
        self.out.configure(state="disabled")

    def _clear_live(self):
        self.out.configure(state="normal")
        ranges = self.out.tag_ranges("live")
        while ranges:
            self.out.delete(ranges[0], ranges[1])
            ranges = self.out.tag_ranges("live")
        self.out.configure(state="disabled")

    def _live(self, text: str, tag=""):
        tags = ("live", tag) if tag else ("live",)
        self._write(text, tags)
        self.out.see("end")

    def load_chat(self):
        """Draw the open chat from disk."""
        from vb import session
        self._stop_clock()
        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.configure(state="disabled")
        msgs = session.messages()
        self._history = [m["content"] for m in msgs if m["role"] == "user"][-50:]
        self._history_at = len(self._history)
        if not msgs:
            self.show_empty()
        else:
            for m in msgs:
                if m["role"] == "user":
                    self._write_you(m["content"])
                else:
                    self._write_answer(m["content"], steps=m.get("steps"),
                                       tokens=m.get("tokens", 0))
        self.out.see("end")
        self.refresh_footer()

    def show_empty(self):
        self._live("Ask for anything.\n\n", "head")
        for line in ("open youtube and search for lofi beats",
                     "research the best budget monitors",
                     "remind me in 10 minutes to stretch",
                     "make a flask hello app in Desktop/demo"):
            self._live(f"  {line}\n", "mono")
        self._live(f"\n{SLASH_HELP}\n", "dim")

    def _write_you(self, prompt: str):
        self._write(f"› {prompt}\n", "you")

    def _write_answer(self, text: str, ok: bool = True, detail: str = "",
                      took: float | None = None, steps=None, tokens: int = 0):
        head, _, rest = (text or "").partition("\n")
        self._write(head + "\n", "bad" if not ok else "head")
        if rest.strip():
            # Skills indent their tabular rows by two spaces; those columns only
            # line up in a monospaced font.
            for line in rest.strip("\n").splitlines():
                if line.startswith("    "):
                    tag = "path"
                elif line.startswith("  "):
                    tag = "mono"
                else:
                    tag = ()
                self._insert_rich(line + "\n", tag)
        if detail:
            self._write(detail + "\n", "dim")
        # A footer line per answer: steps (click to see), copy, time, tokens.
        self._answer_no += 1
        n = self._answer_no
        bits = []
        self.out.configure(state="normal")
        if steps:
            tag = f"steps{n}"
            self.out.insert("end", f"▸ {len(steps)} steps", ("link", tag))
            self.out.tag_bind(tag, "<Button-1>",
                              lambda _e, s=list(steps): self._show_steps(s))
            self.out.insert("end", "   ")
        ctag = f"copy{n}"
        self.out.insert("end", "copy", ("link", ctag))
        self.out.tag_bind(ctag, "<Button-1>", lambda _e, s=text: self._copy(s))
        if took and took >= 2:
            bits.append(f"{took:.1f}s")
        if tokens:
            bits.append(f"{_short_tokens(tokens)} tok")
        if bits:
            self.out.insert("end", "   " + " · ".join(bits), "clock")
        self.out.insert("end", "\n")
        self.out.configure(state="disabled")

    def _copy(self, text: str):
        self.clipboard_clear()
        self.clipboard_append(text)

    def _show_steps(self, steps: list[str]):
        t = self.theme
        win = tk.Toplevel(self)
        win.title("Steps")
        win.configure(bg=t.base)
        win.attributes("-topmost", True)
        box = tk.Text(win, width=80, height=min(24, len(steps) + 1), bg=t.surface,
                      fg=t.text_dim, font=(t.mono, 9), relief="flat", wrap="word",
                      padx=8, pady=6)
        box.insert("1.0", "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1)))
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=10, pady=10)
        win.bind("<Escape>", lambda _e: win.destroy())

    def show_working(self, what: str):
        """The live part of a request: a title, a step line, a ticking clock.

        The clock matters as much as the steps. A skill that reports nothing
        still has to look alive, and "12s" moving is the difference between
        waiting and force-quitting.
        """
        self._clear_live()
        self._steps = []
        self._started = time.monotonic()
        self.watch("busy", what)
        self._live(f"{what}\n", "dim")
        self._live("Starting…\n", "step")
        self._live("0s\n", "liveclock")
        self._tick_clock()

    def _tick_clock(self):
        if not self._started:
            return
        elapsed = time.monotonic() - self._started
        ranges = self.out.tag_ranges("liveclock")
        if ranges:
            self.out.configure(state="normal")
            self.out.delete(ranges[0], ranges[1])
            self.out.insert(ranges[0], f"{elapsed:.0f}s\n", ("live", "liveclock"))
            self.out.configure(state="disabled")
        self._clock_job = self.after(1000, self._tick_clock)

    def step(self, message: str):
        """A progress line from the running skill."""
        if not self._started:
            return
        self._steps.append(message)
        self.watch("step", message)
        ranges = self.out.tag_ranges("step")
        if ranges:
            self.out.configure(state="normal")
            self.out.delete(ranges[-2], ranges[-1])
            self.out.insert(ranges[-2], message + "\n", ("live", "step"))
            self.out.configure(state="disabled")

    def _stop_clock(self):
        if self._clock_job:
            self.after_cancel(self._clock_job)
            self._clock_job = None
        self._started = None

    def show_result(self, res, took: float | None = None):
        self._stop_clock()
        self._clear_live()
        data = getattr(res, "data", None)
        steps = [s.describe(60) for s in getattr(data, "steps", None) or []] \
            or (self._steps if len(self._steps) > 1 else None)
        self.watch("done" if res.ok else "fail", res.text)
        self._write_answer(res.text, ok=res.ok, detail=res.detail, took=took,
                           steps=steps, tokens=_request_tokens())
        self.out.see("end")
        self._show_judge()
        self.refresh_footer()

    # ------------------------------------------------------------- judging
    def _show_judge(self):
        self.judge_lbl.configure(text="was that right?")
        self.bad_btn.pack(side="right", padx=(4, 2))
        self.good_btn.pack(side="right", padx=2)
        self.judge.pack(side="bottom", fill="x", padx=PAD, pady=(0, 2),
                        before=self.body)

    def _hide_judge(self):
        self.judge.pack_forget()

    # ----------------------------------------- offers: save blocks, update
    def offer(self, text: str, yes: str, no: str, on_yes, on_no=None,
              working: str = "Working…"):
        """A question with two buttons above the footer. `on_yes` runs off
        the UI thread and returns the line to show when it is done."""
        self._offer = (on_yes, on_no, working)
        self.watch("offer", text)
        # max(): while the panel is hidden its width can read as 1.
        self.save_lbl.configure(text=text, wraplength=max(
            200, self.winfo_width() - 2 * PAD - 140))
        self.save_yes.set_text(yes)
        self.save_no.set_text(no)
        self.save_yes.pack(side="right", padx=2, pady=6, before=self.save_no)
        self.save_no.pack(side="right", padx=(2, 8), pady=6)
        self.save_strip.pack(side="bottom", fill="x", padx=PAD, pady=(0, 4),
                             before=self.body)

    def offer_save(self, proposal):
        """Ask whether to keep the blocks the forge just tested."""
        from vb import forge
        self.offer(proposal.summary(), "Save", "Not now",
                   lambda: forge.save(proposal), lambda: forge.discard(proposal),
                   working="Saving…")

    def offer_update(self, release, install):
        """A new version is out (update mode "ask")."""
        self.offer(f"{release.summary()} Install it now? I'll restart.", "Install",
                   "Later", install, working=f"Downloading {release.version}…")

    def _save_yes(self):
        offer, self._offer = self._offer, None
        if not offer:
            return
        on_yes, _on_no, working = offer
        self.save_yes.pack_forget()
        self.save_no.pack_forget()
        self.save_lbl.configure(text=working)

        def work():
            try:
                note = on_yes()
            except Exception as exc:
                note = f"That did not work: {exc}"
            self.after(0, self._saved, note or "Done.")
        threading.Thread(target=work, daemon=True).start()

    def _saved(self, note: str):
        self.save_lbl.configure(text=note)
        self.after(3000, self.save_strip.pack_forget)

    def _save_no(self):
        offer, self._offer = self._offer, None
        if offer and offer[1]:
            try:
                offer[1]()
            except Exception:
                pass
        self.save_strip.pack_forget()

    def _judge(self, verdict: str):
        """Record the person's opinion of the answer on screen. Never raises."""
        from vb import testlog
        try:
            marked = testlog.mark_last(verdict)
        except Exception:
            marked = None
        if marked is None:
            self.judge_lbl.configure(text="nothing recorded to mark")
            return
        self.judge_lbl.configure(
            text="noted, thank you" if verdict == "good"
            else "noted — it is in the testing log")
        self.good_btn.pack_forget()
        self.bad_btn.pack_forget()
        self.after(2500, self._hide_judge)

    def _insert_rich(self, line: str, tag):
        """Write a line, rendering the little markdown that reaches us."""
        line = MD_HEADING.sub("", line)
        parts = MD_BOLD.split(line)
        self.out.configure(state="normal")
        for i, part in enumerate(parts):
            if not part:
                continue
            bold = i % 2 == 1
            tags = ("strong",) if bold else ((tag,) if tag else ())
            self.out.insert("end", part, tags)
        self.out.configure(state="disabled")

    def _show_proposal(self, turn: Turn):
        top = turn.matches[0]
        args = ", ".join(f"{k}={v}" for k, v in top.slots.items() if v)
        self.prop_name.configure(text=_ellipsis(top.skill.name.replace("_", " "), 22))
        self.prop_args.configure(text=_ellipsis(args or top.skill.description, 28))
        self.meter.set(top.score)
        self.alt_btn.set_text(f"Other ({len(turn.matches) - 1})"
                              if len(turn.matches) > 1 else "Other")
        self.proposal.pack(side="top", fill="x", padx=PAD, pady=(8, 0),
                           before=self.body)
        self.watch("wait", f"Run {top.skill.name.replace('_', ' ')}"
                           f"{' (' + args + ')' if args else ''}? "
                           "Press Enter to run it.")

    def _hide_proposal(self):
        self.proposal.pack_forget()

    def _show_plan(self, plan, prompt: str):
        """A multi-step answer: show the steps, then let the user start it."""
        self.prop_name.configure(text=f"{len(plan.steps)} steps")
        self.prop_args.configure(text=_ellipsis(plan.steps[0].describe(), 28))
        self.meter.set(1.0)
        self.alt_btn.set_text("No thanks")
        self.run_btn.set_text("Run all")
        self.proposal.pack(side="top", fill="x", padx=PAD, pady=(8, 0), before=self.body)
        self._clear_live()
        self._live("Here is what I would do:\n", "dim")
        for i, step in enumerate(plan.steps, start=1):
            self._live(f"  {i}. {step.describe()}\n", "mono")
            if step.why:
                self._live(f"      {step.why}\n", "path")
        if plan.cannot:
            self._live(f"What I cannot do: {plan.cannot}\n", "dim")
        if plan.note:
            self._live(f"{plan.note}\n", "dim")
        self.watch("wait", f"Plan ready: {len(plan.steps)} steps, starting with "
                           f"{plan.steps[0].describe()}. Press Enter to run them.")
        self.on_state("idle")

    def _show_task(self, prompt: str):
        """A request for the agent loop, waiting on a Go in manual mode."""
        self.prop_name.configure(text="work on it")
        self.prop_args.configure(text=_ellipsis(prompt, 28))
        self.meter.set(1.0)
        self.alt_btn.set_text("No thanks")
        self.run_btn.set_text("Go")
        self.proposal.pack(side="top", fill="x", padx=PAD, pady=(8, 0), before=self.body)
        self._clear_live()
        self._live("No single skill covers this, so I'll work through it in steps. "
                   "I'll ask before anything that cannot be undone.\n", "dim")
        self.watch("wait", "This needs several steps. Press Enter to start, "
                           "and I'll ask before anything that cannot be undone.")
        self.on_state("idle")

    def _ask_approval(self, tool: str, args: dict, reason: str) -> bool:
        """Approval prompt, called from the loop's worker thread.

        Tk may only be touched from the thread that owns it, so the dialog is
        scheduled onto the main loop and this thread waits for the answer.
        """
        from vb import sandbox
        shown = _describe_call(tool, args)
        box: dict = {}
        answered = threading.Event()
        always = ("Yes, allow edits from now on" if sandbox.is_edit_reason(reason)
                  else "Yes, don't ask again for this")

        def ask():
            t = self.theme
            self.watch("wait", f"Waiting for your yes to run {tool}.")
            win = tk.Toplevel(self)
            win.title("VirtualBuddy needs a yes")
            win.configure(bg=t.base)
            win.attributes("-topmost", True)
            win.resizable(False, False)

            def done(answer):
                box["answer"] = answer
                win.destroy()
                answered.set()
                if self._started:
                    self.watch("busy", "Carrying on…" if answer != "no"
                               else "Skipping that step…")

            win.protocol("WM_DELETE_WINDOW", lambda: done("no"))
            tk.Label(win, text=f"It wants to run {tool}, which {reason}.",
                     bg=t.base, fg=t.text, font=font(t, 10, "bold"), anchor="w",
                     justify="left", wraplength=520).pack(fill="x", padx=16, pady=(14, 6))
            body = tk.Text(win, height=min(18, shown.count("\n") + 2), width=78,
                           bg=t.surface, fg=t.text_dim, font=(t.mono, 9),
                           relief="flat", wrap="none", padx=8, pady=6)
            body.tag_configure("add", foreground=t.good)
            body.tag_configure("del", foreground=t.bad)
            for line in shown.splitlines():
                tag = ("add" if line.startswith("+") and not line.startswith("+++")
                       else "del" if line.startswith("-") and not line.startswith("---")
                       else ())
                body.insert("end", line + "\n", tag)
            body.configure(state="disabled")
            body.pack(fill="both", padx=16)
            row = tk.Frame(win, bg=t.base)
            row.pack(fill="x", padx=16, pady=12)
            Button(row, "No", lambda: done("no"), t, width=60, height=28,
                   size=9).pack(side="right", padx=(6, 0))
            Button(row, always, lambda: done("always"), t, width=210, height=28,
                   size=9).pack(side="right", padx=(6, 0))
            Button(row, "Yes", lambda: done("yes"), t, primary=True, width=60,
                   height=28, size=9).pack(side="right")
            win.bind("<Return>", lambda _e: done("yes"))
            win.bind("<Escape>", lambda _e: done("no"))
            win.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - win.winfo_width()) // 2
            y = self.winfo_rooty() + 60
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
            win.focus_force()

        self.after(0, ask)
        if not answered.wait(timeout=180):
            return False           # no answer in three minutes is a no
        answer = box.get("answer")
        if answer == "always":
            sandbox.always_allow(reason)
            self.after(0, self.refresh_footer)
        return answer in ("yes", "always")

    def _ask_continue(self, steps: int, seconds: float) -> bool:
        """The loop reached its step or time limit: keep going, or stop here?

        Called from the loop's worker thread, like `_ask_approval`. No answer
        in three minutes is a stop, and the work so far is kept, so typing
        "continue" later still picks it up.
        """
        box: dict = {}
        answered = threading.Event()
        minutes = seconds / 60
        spent = (f"{steps} steps and {minutes:.0f} min" if minutes >= 1
                 else f"{steps} steps")

        def ask():
            t = self.theme
            self.watch("wait", f"Still working after {spent}. "
                               "Keep going? Answer in the window.")
            win = tk.Toplevel(self)
            win.title("Keep going?")
            win.configure(bg=t.base)
            win.attributes("-topmost", True)
            win.resizable(False, False)

            def done(answer):
                box["answer"] = answer
                win.destroy()
                answered.set()
                self.watch("busy", "Carrying on…" if answer else "Stopping here…")

            win.protocol("WM_DELETE_WINDOW", lambda: done(False))
            tk.Label(win, text=f"This is taking longer than usual: {spent} so far, "
                               "and it isn't finished.",
                     bg=t.base, fg=t.text, font=font(t, 10, "bold"), anchor="w",
                     justify="left", wraplength=420).pack(fill="x", padx=16, pady=(14, 4))
            tk.Label(win, text="Keep going for the same again, or stop and keep what "
                               "is done so far (say \"continue\" later to resume).",
                     bg=t.base, fg=t.text_dim, font=font(t, 9), anchor="w",
                     justify="left", wraplength=420).pack(fill="x", padx=16)
            row = tk.Frame(win, bg=t.base)
            row.pack(fill="x", padx=16, pady=12)
            Button(row, "Stop here", lambda: done(False), t, width=90, height=28,
                   size=9).pack(side="right", padx=(6, 0))
            Button(row, "Keep going", lambda: done(True), t, primary=True, width=100,
                   height=28, size=9).pack(side="right")
            win.bind("<Return>", lambda _e: done(True))
            win.bind("<Escape>", lambda _e: done(False))
            win.update_idletasks()
            from vb import hotkey
            area = hotkey.work_area() or (0, 0, win.winfo_screenwidth(),
                                          win.winfo_screenheight())
            x = area[0] + (area[2] - area[0] - win.winfo_width()) // 2
            y = area[1] + int((area[3] - area[1]) * 0.3)
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
            hotkey.focus(win)

        self.after(0, ask)
        if not answered.wait(timeout=180):
            return False
        return bool(box.get("answer"))

    # -- input -------------------------------------------------------------
    def _get_input(self) -> str:
        return self.entry.get("1.0", "end").strip()

    def _set_input(self, text: str):
        self.entry.delete("1.0", "end")
        if text:
            self.entry.insert("1.0", text)
        self._fit_entry()

    def _fit_entry(self):
        lines = int(self.entry.index("end-1c").split(".")[0])
        self.entry.configure(height=max(1, min(6, lines)))

    def _newline(self, _event):
        self.entry.insert("insert", "\n")
        self._fit_entry()
        return "break"

    def _on_return(self, _event):
        if not self._get_input() and self.turn and self.turn.matches \
                and self.proposal.winfo_ismapped():
            self.run_pending()
        else:
            self.submit()
        return "break"

    def _recall(self, step: int, event=None):
        """Up and Down walk back through what was asked in this chat, but
        only while the cursor is on the first or last line of the box."""
        line = int(self.entry.index("insert").split(".")[0])
        last = int(self.entry.index("end-1c").split(".")[0])
        if (step < 0 and line > 1) or (step > 0 and line < last):
            return None
        if not self._history:
            return "break"
        self._history_at = max(0, min(len(self._history), self._history_at + step))
        self._set_input(self._history[self._history_at]
                        if self._history_at < len(self._history) else "")
        return "break"

    def _send_or_stop(self):
        if self._busy:
            self.stop()
        else:
            self.submit()

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.send_btn.set_text("Stop" if busy else "Ask")

    def stop(self):
        if not self._busy:
            return
        self.agent.cancel()
        self.step("Stopping after this step…")

    # -- slash commands ---------------------------------------------------
    def _slash(self, command: str) -> bool:
        from vb import session
        name, _, arg = command[1:].partition(" ")
        name = name.lower()
        if name in ("new", "clear"):
            self.new_chat()
        elif name in ("chats", "history"):
            self.open_chats()
        elif name in ("folder", "cd"):
            if arg.strip():
                try:
                    session.set_cwd(arg.strip())
                except OSError as exc:
                    self._system(f"Couldn't use that folder: {exc}")
                self.refresh_footer()
            else:
                self._pick_folder()
        elif name == "approvals":
            self._cycle_approvals()
            self._system(f"Approvals: {self._ASK_LABELS[config.get('approvals', 'ask')]}")
        elif name == "tokens":
            from vb import usage
            self._system(usage.report())
        elif name == "export":
            self.export_chat()
        elif name == "stop":
            self.stop()
        elif name in ("help", "?"):
            self._system(SLASH_HELP)
        else:
            return False
        return True

    def _system(self, text: str):
        self._clear_live()
        self._write(text + "\n", "dim")
        self.out.see("end")

    # -- actions ---------------------------------------------------------
    def submit(self):
        prompt = self._get_input()
        if not prompt or self._busy:
            return
        if not self._history or self._history[-1] != prompt:
            self._history.append(prompt)
        self._history_at = len(self._history)
        self._set_input("")
        self._hide_proposal()
        self._hide_judge()
        if prompt.startswith("/") and self._slash(prompt):
            return
        self._clear_live()
        self._write_you(prompt)
        self.on_state("thinking")
        self.show_working("thinking…")
        self._set_busy(True)
        started = time.monotonic()

        def work():
            try:
                turn = self.agent.handle(
                    prompt, on_progress=lambda m: self.after(0, self.step, m))
            except Exception as exc:
                turn = Turn(prompt=prompt)
                turn.result = _note("That went wrong.", f"{type(exc).__name__}: {exc}")
                turn.result.ok = False
            self.after(0, routed, turn)

        def routed(turn):
            self._set_busy(False)
            self._stop_clock()
            self.turn = turn
            if turn.task:
                if turn.auto:
                    self.run_task()
                else:
                    self._show_task(prompt)
            elif turn.plan:
                if turn.auto:
                    self.run_plan()
                else:
                    self._show_plan(turn.plan, prompt)
            elif turn.auto:
                self.run_pending()
            elif turn.needs_confirm:
                self._propose(turn, prompt)
            elif turn.result:
                self.show_result(turn.result, took=time.monotonic() - started)
                self.on_state("talk")
                self.after(1600, lambda: self.on_state("idle"))
            else:
                self._clear_live()
                self.watch("idle", "")

        threading.Thread(target=work, daemon=True).start()

    def _propose(self, turn: Turn, prompt: str):
        if turn.auto:
            self.run_pending()
        elif turn.needs_confirm:
            self._show_proposal(turn)
            self._clear_live()
            self._live("Run it, or pick another match.\n", "dim")
            self.on_state("idle")
        elif turn.result:
            self.show_result(turn.result)
            self.on_state("talk")
            self.after(1600, lambda: self.on_state("idle"))

    def run_pending(self, choice: int = 0):
        if not self.turn or self._busy:
            return
        if self.turn.task:
            return self.run_task()
        if self.turn.plan:
            return self.run_plan()
        self._hide_proposal()
        skill = self.turn.matches[min(choice, len(self.turn.matches) - 1)].skill
        self.show_working(skill.name.replace("_", " "))
        self.on_state("working")
        self._set_busy(True)
        turn = self.turn
        started = time.monotonic()

        def work():
            try:
                res = self.agent.confirm(turn, choice=choice,
                                         on_progress=lambda m: self.after(0, self.step, m))
            except Exception as exc:
                res = _note("That went wrong.", f"{type(exc).__name__}: {exc}")
                res.ok = False
            self.after(0, done, res)

        def done(res):
            self._set_busy(False)
            self._stop_clock()
            self.show_result(res, took=time.monotonic() - started)
            self.on_state("talk")
            self.after(1800, lambda: self.on_state("idle"))

        threading.Thread(target=work, daemon=True).start()

    def run_task(self):
        """Hand the request to the agent loop and watch it work."""
        turn = self.turn
        if not turn or not turn.task or self._busy:
            return
        self._hide_proposal()
        self.run_btn.set_text("Run")
        self.show_working("working on it")
        self.on_state("working")
        self._set_busy(True)
        started = time.monotonic()

        def work():
            # try/finally: `done` is the only thing that clears busy.
            res = None
            try:
                res = self.agent.run_task(
                    turn, approve=self._ask_approval,
                    on_progress=lambda m: self.after(0, self.step, m),
                    extend=self._ask_continue)
            except Exception as exc:
                res = _note("That went wrong while I was working on it.",
                            f"{type(exc).__name__}: {exc}")
                res.ok = False
            finally:
                self.after(0, done, res)

        def done(res):
            self._set_busy(False)
            self._stop_clock()
            out = turn.outcome
            if out and out.steps:
                extra = []
                if out.escalated:
                    extra.append("asked a stronger model")
                if out.verdict and not out.verdict.passed:
                    extra.append(out.verdict.summary)
                if extra:
                    res.detail = (res.detail + "  " if res.detail else "") + \
                        "(" + "; ".join(extra) + ")"
            self.show_result(res, took=time.monotonic() - started)
            self.on_state("talk")
            self.after(1800, lambda: self.on_state("idle"))
            if out and out.stopped:
                self.offer(f"I stopped after {len(out.steps)} steps without "
                           "finishing. Everything so far is kept.",
                           "Continue", "Leave it", self._continue_soon,
                           working="Continuing…")

        threading.Thread(target=work, daemon=True).start()

    def _continue_soon(self) -> str:
        self.after(0, lambda: (self._set_input("continue"), self.submit()))
        return "Continuing…"

    def run_plan(self):
        """Run every step of the plan, in order."""
        turn = self.turn
        if not turn or not turn.plan or self._busy:
            return
        self._hide_proposal()
        self.run_btn.set_text("Run")
        self.show_working(f"{len(turn.plan.steps)} steps")
        self.on_state("working")
        self._set_busy(True)
        started = time.monotonic()

        def work():
            try:
                res = self.agent.run_plan(
                    turn, on_progress=lambda m: self.after(0, self.step, m))
            except Exception as exc:
                res = _note("That went wrong.", f"{type(exc).__name__}: {exc}")
                res.ok = False
            self.after(0, done, res)

        def done(res):
            self._set_busy(False)
            self._stop_clock()
            self.show_result(res, took=time.monotonic() - started)
            self.on_state("talk")
            self.after(1800, lambda: self.on_state("idle"))

        threading.Thread(target=work, daemon=True).start()

    def next_match(self):
        """Cycle the proposal through the alternatives the router offered."""
        if self.turn and self.turn.task:      # "No thanks" on a piece of work
            self.turn.task = False
            self._hide_proposal()
            self.run_btn.set_text("Run")
            self.show_result(_note("Left that one.",
                                   "Ask again, or say it as one thing at a time."))
            return
        if self.turn and self.turn.plan:      # "No thanks" on a plan
            self.turn.plan = None
            self._hide_proposal()
            self.run_btn.set_text("Run")
            self.show_result(_note("Dropped that plan.",
                                   "Ask again, or say it as one thing at a time."))
            return
        if not self.turn or len(self.turn.matches) < 2:
            return
        self.turn.matches = self.turn.matches[1:] + self.turn.matches[:1]
        self._show_proposal(self.turn)

    # -- chats -------------------------------------------------------------
    def new_chat(self):
        if self._busy:
            return
        from vb import session
        session.new()
        self._hide_proposal()
        self._hide_judge()
        self.turn = None
        self.load_chat()

    def open_chat(self, cid: str):
        from vb import session
        if self._busy or not session.switch(cid):
            return
        self._hide_proposal()
        self._hide_judge()
        self.turn = None
        self.load_chat()

    def export_chat(self):
        from tkinter import filedialog
        from vb import session
        text = session.export()
        if not text:
            return
        name = session.safe_name(session.current()["title"]) + ".md"
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".md",
                                            initialfile=name,
                                            filetypes=[("Markdown", "*.md")])
        if path:
            Path(path).write_text(text, "utf-8")
            self._system(f"Saved to {path}")

    def open_chats(self):
        """The chat list: search, open, rename, delete, export."""
        from vb import session
        if self._chats_win is not None and self._chats_win.winfo_exists():
            self._chats_win.lift()
            return
        t = self.theme
        win = tk.Toplevel(self)
        self._chats_win = win
        win.title("Chats")
        win.configure(bg=t.base)
        win.attributes("-topmost", True)
        win.geometry(f"340x{self.winfo_height()}+{max(0, self.winfo_rootx() - 346)}"
                     f"+{self.winfo_rooty()}")
        query = tk.StringVar()
        search = tk.Entry(win, textvariable=query, bg=t.surface_hi, fg=t.text, bd=0,
                          insertbackground=t.accent, font=font(t, 10),
                          highlightthickness=1, highlightbackground=t.line)
        search.pack(fill="x", padx=10, pady=(10, 6), ipady=5)
        lst = tk.Listbox(win, bg=t.surface, fg=t.text, bd=0, highlightthickness=0,
                         selectbackground=t.accent, selectforeground=t.base,
                         font=font(t, 10), activestyle="none")
        lst.pack(fill="both", expand=True, padx=10)
        rows: list[dict] = []

        def refill(*_):
            rows.clear()
            lst.delete(0, "end")
            current = session.current()["id"]
            for c in session.list_chats(query.get()):
                rows.append(c)
                when = time.strftime("%d %b", time.localtime(c["updated"]))
                mark = "● " if c["id"] == current else "  "
                lst.insert("end", f"{mark}{c['title']}   · {when}")

        def chosen():
            sel = lst.curselection()
            return rows[sel[0]] if sel else None

        def do_open(_e=None):
            c = chosen()
            if c:
                self.open_chat(c["id"])
                refill()

        def do_rename():
            c = chosen()
            if not c:
                return
            from tkinter import simpledialog
            title = simpledialog.askstring("Rename chat", "New name:",
                                           initialvalue=c["title"], parent=win)
            if title:
                session.rename(c["id"], title)
                refill()
                self.refresh_footer()

        def do_delete():
            c = chosen()
            if not c:
                return
            from tkinter import messagebox
            if messagebox.askyesno("Delete chat", f"Delete “{c['title']}”? "
                                   "This cannot be undone.", parent=win):
                was_open = c["id"] == session.current()["id"]
                session.delete(c["id"])
                if was_open:
                    self.load_chat()
                refill()

        def do_new():
            self.new_chat()
            refill()

        query.trace_add("write", refill)
        lst.bind("<Double-Button-1>", do_open)
        lst.bind("<Return>", do_open)
        row = tk.Frame(win, bg=t.base)
        row.pack(fill="x", padx=10, pady=10)
        for label, cmd, primary in (("Open", do_open, True), ("New", do_new, False),
                                    ("Rename", do_rename, False),
                                    ("Delete", do_delete, False)):
            Button(row, label, cmd, t, primary=primary, width=70, height=26,
                   size=9).pack(side="left", padx=(0, 6))
        win.bind("<Escape>", lambda _e: win.destroy())
        refill()
        search.focus_set()

    # -- header / footer -------------------------------------------------
    def _mode_label(self) -> str:
        return "Auto" if config.get("mode") == "auto" else "Manual"

    def _toggle_mode(self):
        config.set("mode", "manual" if config.get("mode") == "auto" else "auto")
        self.mode_btn.set_text(self._mode_label())
        self.refresh_footer()

    def _cycle_avatar(self):
        nxt = themes.next_after(config.get("avatar"))
        config.set("avatar", nxt)
        self.restyle(themes.get(nxt))
        self.on_avatar(nxt)

    _ASK_LABELS = {"ask": "● asks first", "edits": "●● edits allowed",
                   "all": "●●● allows all"}

    def refresh_footer(self):
        from vb import session
        state = llm.status()
        chat = session.current()
        self.title_lbl.configure(text=_ellipsis(chat["title"], 34))
        # Where commands will run, so "the project" is never a guess.
        chosen = session.chosen_cwd()
        name = Path(chosen).name if chosen else "whole PC"
        self.dir_chip.configure(text=f"📁 {name[:22]}")
        level = config.get("approvals", "ask")
        self.ask_chip.configure(text=self._ASK_LABELS.get(level, self._ASK_LABELS["ask"]),
                                fg=self.theme.accent if level != "ask" else self.theme.text)
        self.tok_chip.configure(text=f"{_short_tokens(chat['tokens'])} tok"
                                if chat["tokens"] else "")
        self.foot.configure(text=_ellipsis(state["message"], 40))

    def _pick_folder(self):
        from tkinter import filedialog
        from vb import session
        start = session.chosen_cwd() or session.cwd()
        picked = filedialog.askdirectory(parent=self, initialdir=start,
                                         title="Work in which folder?")
        if picked:
            session.set_cwd(picked)
            self.refresh_footer()

    def _clear_folder(self):
        from vb import session
        session.clear_cwd()
        self.refresh_footer()

    def _cycle_approvals(self):
        from vb import sandbox
        levels = sandbox.APPROVAL_LEVELS
        now = config.get("approvals", "ask")
        nxt = levels[(levels.index(now) + 1) % len(levels)] if now in levels else "edits"
        config.set("approvals", nxt)
        self.refresh_footer()

    # -- resizing ----------------------------------------------------------
    def _grip_start(self, event):
        self._grip = (event.x_root, event.y_root, self.winfo_width(), self.winfo_height())

    def _grip_move(self, event):
        x0, y0, w0, h0 = self._grip
        w = max(MIN_W, w0 + event.x_root - x0)
        h = max(MIN_H, h0 + event.y_root - y0)
        self.geometry(f"{w}x{h}+{self.winfo_x()}+{self.winfo_y()}")

    def _grip_end(self, _event):
        config.set("panel_size", [self.winfo_width(), self.winfo_height()])

    # -- theming ---------------------------------------------------------
    def restyle(self, t: Theme):
        self.theme = t
        self.configure(bg=t.base, highlightbackground=t.line)
        for frame in (self.header, self.body, self.footbar):
            frame.configure(bg=t.base)
        self.title_lbl.configure(bg=t.base, fg=t.text)
        self.well.configure(bg=t.surface_hi, highlightbackground=t.line,
                            highlightcolor=t.accent)
        self.prompt_mark.configure(bg=t.surface_hi, fg=t.accent)
        self.entry.configure(bg=t.surface_hi, fg=t.text, insertbackground=t.accent)
        self.proposal.configure(bg=t.surface, highlightbackground=t.line)
        self._prop_col.configure(bg=t.surface)
        self.prop_name.configure(bg=t.surface, fg=t.text)
        self.prop_args.configure(bg=t.surface, fg=t.text_faint)
        self.out.configure(bg=t.base, fg=t.text_dim)
        self.scroll.configure(troughcolor=t.base, bg=t.line)
        self.foot.configure(bg=t.base, fg=t.text_faint)
        self.tok_chip.configure(bg=t.base, fg=t.text_faint)
        self.grip.configure(bg=t.base, fg=t.text_faint)
        for chip in (self.dir_chip, self.ask_chip):
            chip.configure(bg=t.surface, fg=t.text)
        self.refresh_footer()
        self.avatar_btn.set_text(t.label)
        for w in (self.mode_btn, self.avatar_btn, self.send_btn, self.run_btn,
                  self.alt_btn, self.chats_btn, self.new_btn):
            w.restyle(t)
        self.meter.restyle(t)
        self._tags()

    # -- window ----------------------------------------------------------
    def show_at(self, x: int, y: int):
        w, h = panel_size()
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.deiconify()
        self.lift()
        self.entry.focus_force()

    def show_centered(self):
        """The command bar: the same panel, top-centre of the screen the
        mouse is on, with the keyboard — from any app, via the hotkey."""
        from vb import hotkey
        self.update_idletasks()
        w, h = panel_size()
        area = hotkey.work_area() or (0, 0, self.winfo_screenwidth(),
                                      self.winfo_screenheight())
        left, top, right, bottom = area
        x = left + (right - left - w) // 2
        y = top + int((bottom - top) * 0.12)
        self.geometry(f"{w}x{h}{x:+d}{y:+d}")
        self.deiconify()
        hotkey.focus(self)
        self.entry.focus_force()
        self.entry.tag_add("sel", "1.0", "end-1c")

    def hide(self):
        self.withdraw()


def _describe_call(tool: str, args: dict) -> str:
    """What the approval dialog shows. A file write is a diff against what is
    there now, so the person sees the change, not a wall of new text."""
    path = str(args.get("path", "") or "")
    if tool in ("write_file", "edit_file") and path:
        try:
            old = Path(path).read_text("utf-8", errors="replace").splitlines()
        except OSError:
            old = None
        if tool == "write_file":
            new = str(args.get("content", "")).splitlines()
        else:
            find, repl = str(args.get("find", args.get("old", ""))), \
                str(args.get("replace", args.get("new", "")))
            new = ("\n".join(old or []).replace(find, repl, 1)).splitlines() \
                if old is not None and find else None
        if new is not None:
            if old is None:
                head = f"new file {path}\n"
                return head + "\n".join("+" + line for line in new[:200])
            diff = list(difflib.unified_diff(old, new, f"a/{Path(path).name}",
                                             f"b/{Path(path).name}", lineterm="", n=2))
            if diff:
                return f"{path}\n" + "\n".join(diff[:300])
    return "\n".join(f"{k}: {str(v)[:600]}" for k, v in args.items())
