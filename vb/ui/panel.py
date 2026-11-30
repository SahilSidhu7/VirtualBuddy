"""The command panel: ask, see what matched, run it, read the answer.

Three states, all real: empty (before anything is asked), proposed (a match
waiting for a yes), and answered. Work happens on a worker thread so the sprite
keeps animating while a page is being scraped.
"""
from __future__ import annotations

import threading
import time
import tkinter as tk

from vb import config, llm
from vb.agent import Agent, Turn
from vb.ui import theme as themes
from vb.ui.theme import Theme
from vb.ui.widgets import Button, Meter, drag_by, font

import re

W, H = 420, 460
PAD = 14
PROP_TEXT_W = 178      # panel width minus the meter and the two buttons

MD_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
MD_HEADING = re.compile(r"^#{1,6}\s*")


def _ellipsis(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _note(text: str, detail: str = ""):
    from vb.registry import Result
    return Result(text=text, detail=detail)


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

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=self.theme.base, highlightthickness=1,
                       highlightbackground=self.theme.line)
        self.geometry(f"{W}x{H}")
        # Without this the toplevel grows to whatever its widest child asks for,
        # and the right-hand buttons end up outside the visible window.
        self.pack_propagate(False)

        self._build()
        self.bind("<Escape>", lambda _e: self.on_close())

    # -- construction ----------------------------------------------------
    def _build(self):
        t = self.theme
        self.header = tk.Frame(self, bg=t.base, height=44)
        self.header.pack(fill="x", padx=PAD, pady=(PAD, 6))
        self.header.pack_propagate(False)
        drag_by(self.header, self)

        self.title_lbl = tk.Label(self.header, text="VirtualBuddy", bg=t.base,
                                  fg=t.text, font=font(t, 12, "bold"))
        self.title_lbl.pack(side="left")
        drag_by(self.title_lbl, self)

        self.mode_btn = Button(self.header, self._mode_label(), self._toggle_mode,
                               t, width=86, height=26, size=9)
        self.mode_btn.pack(side="right")
        self.avatar_btn = Button(self.header, t.label, self._cycle_avatar, t,
                                 width=64, height=26, size=9)
        self.avatar_btn.pack(side="right", padx=(0, 8))

        # input well
        self.well = tk.Frame(self, bg=t.surface_hi, highlightthickness=1,
                             highlightbackground=t.line, highlightcolor=t.accent)
        self.well.pack(fill="x", padx=PAD)
        self.prompt_mark = tk.Label(self.well, text="›", bg=t.surface_hi,
                                    fg=t.accent, font=(t.mono, 13))
        self.prompt_mark.pack(side="left", padx=(10, 4))
        self.entry = tk.Entry(self.well, bg=t.surface_hi, fg=t.text, bd=0,
                              insertbackground=t.accent, font=font(t, 11),
                              highlightthickness=0)
        self.entry.pack(side="left", fill="x", expand=True, ipady=9)
        # Enter asks; Enter again on a waiting proposal runs it, so the whole
        # manual-mode loop is keyboard-only.
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<Up>", lambda _e: self._recall(-1))
        self.entry.bind("<Down>", lambda _e: self._recall(1))
        self.send_btn = Button(self.well, "Ask", self.submit, t, primary=True,
                               width=58, height=26, size=9)
        self.send_btn.pack(side="right", padx=6, pady=6)
        # No microphone button yet. Voice worked, but "press Talk, wait for a
        # download, hope the wake word lands" is not a feature, it is a chore.
        # vb/voice.py stays; it comes back when the setup is one click and the
        # buddy can answer out loud.

        # proposal strip — only visible when a match is waiting on a yes
        # Buttons are packed before the label so a long skill signature can
        # never squeeze them out of the row.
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

        # Fixed width with propagation off: a Tk label never shrinks below its
        # natural size, so without this a long skill signature widens the row
        # past the panel edge and shoves the buttons off-screen.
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

        # output
        body = tk.Frame(self, bg=t.base)
        body.pack(fill="both", expand=True, padx=PAD, pady=(10, 4))
        self.out = tk.Text(body, bg=t.base, fg=t.text_dim, bd=0, wrap="word",
                           font=font(t, 10), highlightthickness=0, padx=2, pady=2,
                           spacing1=2, spacing3=4, cursor="arrow")
        self.scroll = tk.Scrollbar(body, command=self.out.yview, width=8,
                                   troughcolor=t.base, bg=t.line, bd=0,
                                   highlightthickness=0, relief="flat")
        self.out.configure(yscrollcommand=self.scroll.set)
        self.out.pack(side="left", fill="both", expand=True)
        self.scroll.pack(side="right", fill="y")
        self._tags()
        self.show_empty()

        # Was that right? Hidden until there is an answer to judge.
        #
        # This is the highest-value thing the panel collects. The critic grades
        # every run automatically, but it is not reliable on its own — on the
        # first verified harvest it passed every answer while an independent
        # checker found a third of them factually wrong. Two buttons at the
        # moment the person is already looking at the answer is the only cheap
        # way to get a label that is actually true.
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

        # Keep what was learned? The forge proposes new blocks in the
        # background after a run that worked; nothing is written to the
        # library until this gets a Save.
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
                                 wraplength=W - 2 * PAD - 140)
        self.save_lbl.pack(side="left", fill="x", expand=True, padx=(10, 4), pady=6)
        self._offer = None

        # Bottom bar. Left: the working folder (click to pick one, right-click
        # for the whole PC) and how much it asks (click to cycle). Right: the
        # model's status.
        self.footbar = tk.Frame(self, bg=t.base)
        self.footbar.pack(fill="x", padx=PAD, pady=(0, 10))
        self.dir_chip = tk.Label(self.footbar, text="", bg=t.surface, fg=t.text,
                                 font=font(t, 9), padx=6, pady=1, cursor="hand2")
        self.dir_chip.pack(side="left")
        self.dir_chip.bind("<Button-1>", lambda _e: self._pick_folder())
        self.dir_chip.bind("<Button-3>", lambda _e: self._clear_folder())
        self.ask_chip = tk.Label(self.footbar, text="", bg=t.surface, fg=t.text,
                                 font=font(t, 9), padx=6, pady=1, cursor="hand2")
        self.ask_chip.pack(side="left", padx=(6, 0))
        self.ask_chip.bind("<Button-1>", lambda _e: self._cycle_approvals())
        self.foot = tk.Label(self.footbar, text="", bg=t.base, fg=t.text_faint,
                             font=font(t, 9), anchor="e")
        self.foot.pack(side="right", fill="x", expand=True)
        self.refresh_footer()

    def _tags(self):
        t = self.theme
        self.out.tag_configure("head", foreground=t.text, font=font(t, 11, "bold"),
                               spacing3=6)
        self.out.tag_configure("dim", foreground=t.text_faint)
        self.out.tag_configure("bad", foreground=t.bad)
        self.out.tag_configure("mono", font=(t.mono, 9), foreground=t.text_dim)
        self.out.tag_configure("path", font=(t.mono, 8), foreground=t.text_faint,
                               spacing3=6)
        self.out.tag_configure("step", foreground=t.accent, font=font(t, 10))
        self.out.tag_configure("clock", font=(t.mono, 9), foreground=t.text_faint)
        self.out.tag_configure("strong", foreground=t.text, font=font(t, 10, "bold"))

    # -- states ----------------------------------------------------------
    def show_empty(self):
        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.insert("end", "Ask for anything I have a skill for.\n\n", "head")
        for line in ("research the best budget monitors",
                     "search the web for tide times in goa",
                     "read that link and give me the gist",
                     "open chrome"):
            self.out.insert("end", f"  {line}\n", "mono")
        self.out.insert("end",
                        "\nManual mode shows the match first. Auto runs it.\n", "dim")
        self.out.configure(state="disabled")

    def show_working(self, what: str):
        """Start the working view: a title, a live step line, a ticking clock.

        The clock matters as much as the steps. A skill that reports nothing
        still has to look alive, and "12s" moving is the difference between
        waiting and force-quitting.
        """
        self._steps = []
        self._started = time.monotonic()
        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.insert("end", f"{what}\n", "head")
        self.out.insert("end", "Starting…\n", "step")
        self.out.insert("end", "0s\n", "clock")
        self.out.configure(state="disabled")
        self._tick_clock()

    def _tick_clock(self):
        if not self._started:
            return
        elapsed = time.monotonic() - self._started
        self.out.configure(state="normal")
        try:
            self.out.delete("clockline.first", "clockline.last")
        except tk.TclError:
            pass
        ranges = self.out.tag_ranges("clock")
        if ranges:
            self.out.delete(ranges[0], ranges[1])
            self.out.insert(ranges[0], f"{elapsed:.0f}s\n", "clock")
        self.out.configure(state="disabled")
        self._clock_job = self.after(1000, self._tick_clock)

    def step(self, message: str):
        """A progress line from the running skill."""
        if not self._started:
            return
        self._steps.append(message)
        self.out.configure(state="normal")
        ranges = self.out.tag_ranges("step")
        if ranges:
            self.out.delete(ranges[0], ranges[1])
            self.out.insert(ranges[0], message + "\n", "step")
        self.out.configure(state="disabled")

    def _stop_clock(self):
        if self._clock_job:
            self.after_cancel(self._clock_job)
            self._clock_job = None
        self._started = None

    def show_result(self, res, took: float | None = None):
        self._stop_clock()
        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        head, _, rest = res.text.partition("\n")
        self.out.insert("end", head + "\n", "bad" if not res.ok else "head")
        if rest.strip():
            # Skills indent their tabular rows by two spaces; those columns only
            # line up in a monospaced font.
            for line in rest.strip("\n").splitlines():
                if line.startswith("    "):        # the path under an entry
                    tag = "path"
                elif line.startswith("  "):        # a data row
                    tag = "mono"
                else:
                    tag = ()
                self._insert_rich(line + "\n", tag)
        if res.detail:
            self.out.insert("end", "\n" + res.detail + "\n", "dim")
        if took and took >= 2:
            self.out.insert("end", f"\ntook {took:.1f}s\n", "clock")
        self.out.configure(state="disabled")
        self.out.see("1.0")
        self._show_judge()

    # ------------------------------------------------------------- judging
    def _show_judge(self):
        self.judge_lbl.configure(text="was that right?")
        # Re-packed every time: `_judge` unpacks them after a click, and
        # without this the next answer would show the strip with no buttons.
        self.bad_btn.pack(side="right", padx=(4, 2))
        self.good_btn.pack(side="right", padx=2)
        self.judge.pack(fill="x", padx=PAD, pady=(0, 2), before=self.foot)

    def _hide_judge(self):
        self.judge.pack_forget()

    # ----------------------------------------- offers: save blocks, update
    def offer(self, text: str, yes: str, no: str, on_yes, on_no=None,
              working: str = "Working…"):
        """A question with two buttons above the footer. `on_yes` runs off
        the UI thread and returns the line to show when it is done."""
        self._offer = (on_yes, on_no, working)
        self.save_lbl.configure(text=text)
        self.save_yes.set_text(yes)
        self.save_no.set_text(no)
        self.save_yes.pack(side="right", padx=2, pady=6, before=self.save_no)
        self.save_no.pack(side="right", padx=(2, 8), pady=6)
        self.save_strip.pack(fill="x", padx=PAD, pady=(0, 4), before=self.foot)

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
        """Record the person's opinion of the answer on screen.

        Never allowed to raise: this is bookkeeping hanging off a button, and
        a traceback here would land in the Tk callback and leave the panel in
        an odd state over something that is not the answer.
        """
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
        """Write a line, rendering the little markdown that reaches us.

        Sources are the web and a language model, and both produce **bold** and
        leading #. Printing the asterisks verbatim looks like a bug, and a full
        markdown parser is far more than this needs.
        """
        line = MD_HEADING.sub("", line)
        parts = MD_BOLD.split(line)
        for i, part in enumerate(parts):
            if not part:
                continue
            bold = i % 2 == 1
            tags = ("strong",) if bold else ((tag,) if tag else ())
            self.out.insert("end", part, tags)

    def _show_proposal(self, turn: Turn):
        top = turn.matches[0]
        args = ", ".join(f"{k}={v}" for k, v in top.slots.items() if v)
        self.prop_name.configure(text=_ellipsis(top.skill.name.replace("_", " "), 22))
        self.prop_args.configure(text=_ellipsis(args or top.skill.description, 28))
        self.meter.set(top.score)
        self.alt_btn.set_text(f"Other ({len(turn.matches) - 1})"
                              if len(turn.matches) > 1 else "Other")
        self.proposal.pack(fill="x", padx=PAD, pady=(10, 0),
                           before=self.out.master)

    def _hide_proposal(self):
        self.proposal.pack_forget()

    def _show_plan(self, plan, prompt: str):
        """A multi-step answer: show the steps, then let the user start it."""
        self.prop_name.configure(text=f"{len(plan.steps)} steps")
        self.prop_args.configure(text=_ellipsis(plan.steps[0].describe(), 28))
        self.meter.set(1.0)
        self.alt_btn.set_text("No thanks")
        self.run_btn.set_text("Run all")
        self.proposal.pack(fill="x", padx=PAD, pady=(10, 0), before=self.out.master)

        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.insert("end", f"“{prompt}”\n", "head")
        self.out.insert("end", "Here is what I would do:\n\n", "dim")
        for i, step in enumerate(plan.steps, start=1):
            self.out.insert("end", f"  {i}. {step.describe()}\n", "mono")
            if step.why:
                self.out.insert("end", f"      {step.why}\n", "path")
        if plan.cannot:
            self.out.insert("end", f"\nWhat I cannot do: {plan.cannot}\n", "dim")
        if plan.note:
            self.out.insert("end", f"{plan.note}\n", "dim")
        self.out.configure(state="disabled")
        self.on_state("idle")

    def _show_task(self, prompt: str):
        """A request for the agent loop. There are no steps to show yet — the
        loop decides them as it goes — so this offers the work, not a plan."""
        self.prop_name.configure(text="work on it")
        self.prop_args.configure(text=_ellipsis(prompt, 28))
        self.meter.set(1.0)
        self.alt_btn.set_text("No thanks")
        self.run_btn.set_text("Go")
        self.proposal.pack(fill="x", padx=PAD, pady=(10, 0), before=self.out.master)

        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.insert("end", f"“{prompt}”\n", "head")
        self.out.insert("end",
                        "No single skill covers this, so I'll work through it in "
                        "steps — looking at what each one returns before choosing "
                        "the next. I'll ask before anything that cannot be undone.\n",
                        "dim")
        self.out.configure(state="disabled")
        self.on_state("idle")

    def _ask_approval(self, tool: str, args: dict, reason: str) -> bool:
        """Approval prompt, called from the loop's worker thread.

        Tk may only be touched from the thread that owns it, so the dialog is
        scheduled onto the main loop and this thread waits for the answer.
        """
        from vb import sandbox
        shown = "\n".join(f"{k}: {str(v)[:300]}" for k, v in args.items())
        box: dict = {}
        answered = threading.Event()
        always = ("Yes, allow edits from now on" if sandbox.is_edit_reason(reason)
                  else "Yes, don't ask again for this")

        def ask():
            t = self.theme
            win = tk.Toplevel(self)
            win.title("VirtualBuddy needs a yes")
            win.configure(bg=t.base)
            win.attributes("-topmost", True)
            win.resizable(False, False)

            def done(answer):
                box["answer"] = answer
                win.destroy()
                answered.set()

            win.protocol("WM_DELETE_WINDOW", lambda: done("no"))
            tk.Label(win, text=f"It wants to run {tool}, which {reason}.",
                     bg=t.base, fg=t.text, font=font(t, 10, "bold"), anchor="w",
                     justify="left", wraplength=480).pack(fill="x", padx=16, pady=(14, 6))
            body = tk.Text(win, height=min(14, shown.count("\n") + 2), width=64,
                           bg=t.surface, fg=t.text_dim, font=(t.mono, 9),
                           relief="flat", wrap="word", padx=8, pady=6)
            body.insert("1.0", shown)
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

    # -- actions ---------------------------------------------------------
    def _on_return(self, _event):
        if not self.entry.get().strip() and self.turn and self.turn.matches \
                and self.proposal.winfo_ismapped():
            self.run_pending()
        else:
            self.submit()

    def _recall(self, step: int):
        """Up and Down walk back through what was asked this session."""
        if not self._history:
            return "break"
        self._history_at = max(0, min(len(self._history),
                                      self._history_at + step))
        self.entry.delete(0, "end")
        if self._history_at < len(self._history):
            self.entry.insert(0, self._history[self._history_at])
        return "break"

    def submit(self):
        prompt = self.entry.get().strip()
        if not prompt or self._busy:
            return
        if not self._history or self._history[-1] != prompt:
            self._history.append(prompt)
        self._history_at = len(self._history)
        self.entry.delete(0, "end")
        self._hide_proposal()
        self.on_state("thinking")

        # Routing is instant, but the planner asks the model, which is not.
        # Run the whole thing off-thread and show the working view meanwhile.
        self.show_working(prompt)
        self._busy = True
        started = time.monotonic()

        def work():
            turn = self.agent.handle(
                prompt, on_progress=lambda m: self.after(0, self.step, m))
            self.after(0, routed, turn)

        def routed(turn):
            self._busy = False
            self._stop_clock()
            self.turn = turn
            if turn.task:
                if turn.auto:
                    self.run_task()
                else:
                    self._show_task(prompt)
            elif turn.plan:
                self._show_plan(turn.plan, prompt)
            elif turn.auto:
                self.run_pending()
            elif turn.needs_confirm:
                self._propose(turn, prompt)
            elif turn.result:
                self.show_result(turn.result, took=time.monotonic() - started)
                self.on_state("talk")
                self.after(1600, lambda: self.on_state("idle"))

        threading.Thread(target=work, daemon=True).start()

    def _propose(self, turn: Turn, prompt: str):
        if turn.auto:
            self.run_pending()
        elif turn.needs_confirm:
            self._show_proposal(turn)
            self.out.configure(state="normal")
            self.out.delete("1.0", "end")
            self.out.insert("end", f"“{prompt}”\n", "head")
            self.out.insert("end", "Run it, or pick another match.\n", "dim")
            self.out.configure(state="disabled")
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
        self._busy = True
        turn = self.turn
        started = time.monotonic()

        def report(message: str):
            # Called from the worker thread; Tk is only safe from its own.
            self.after(0, self.step, message)

        def work():
            res = self.agent.confirm(turn, choice=choice, on_progress=report)
            self.after(0, done, res)

        def done(res):
            self._busy = False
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
        self._busy = True
        started = time.monotonic()

        def work():
            # try/finally, not try/except: whatever happens, `done` has to run.
            # It is the only thing that clears `_busy`, and a worker that dies
            # without it leaves the panel refusing every further request with
            # no sign of why.
            try:
                res = self.agent.run_task(
                    turn, approve=self._ask_approval,
                    on_progress=lambda m: self.after(0, self.step, m))
            except Exception as exc:
                res = _note("That went wrong while I was working on it.",
                            f"{type(exc).__name__}: {exc}")
                res.ok = False
            finally:
                self.after(0, done, res)

        def done(res):
            self._busy = False
            self._stop_clock()
            out = turn.outcome
            if out and out.steps:
                extra = f"{len(out.steps)} steps"
                if out.escalated:
                    extra += ", asked a stronger model"
                if out.verdict and not out.verdict.passed:
                    extra += f" — {out.verdict.summary}"
                res.detail = (res.detail + "  " if res.detail else "") + f"({extra})"
            self.show_result(res, took=time.monotonic() - started)
            self.on_state("talk")
            self.after(1800, lambda: self.on_state("idle"))
            if out and out.stopped:
                # Ran out of steps or time: everything so far is parked in the
                # session; one click carries on from there.
                self.offer(f"I stopped after {len(out.steps)} steps without "
                           "finishing. Everything so far is kept.",
                           "Continue", "Leave it", self._continue_soon,
                           working="Continuing…")

        threading.Thread(target=work, daemon=True).start()

    def _continue_soon(self) -> str:
        self.after(0, lambda: (self.entry.delete(0, "end"),
                               self.entry.insert(0, "continue"), self.submit()))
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
        self._busy = True
        started = time.monotonic()

        def work():
            res = self.agent.run_plan(
                turn, on_progress=lambda m: self.after(0, self.step, m))
            self.after(0, done, res)

        def done(res):
            self._busy = False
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
        state = llm.status()
        # Where commands will run, so "the project" is never a guess.
        from pathlib import Path as _P
        from vb import session
        chosen = session.chosen_cwd()
        name = _P(chosen).name if chosen else "whole PC"
        self.dir_chip.configure(text=f"📁 {name[:22]}")
        level = config.get("approvals", "ask")
        self.ask_chip.configure(text=self._ASK_LABELS.get(level, self._ASK_LABELS["ask"]),
                                fg=self.theme.accent if level != "ask" else self.theme.text)
        self.foot.configure(text=state["message"])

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

    # -- theming ---------------------------------------------------------
    def restyle(self, t: Theme):
        self.theme = t
        self.configure(bg=t.base, highlightbackground=t.line)
        for frame in (self.header, self.out.master):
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
        self.footbar.configure(bg=t.base)
        for chip in (self.dir_chip, self.ask_chip):
            chip.configure(bg=t.surface, fg=t.text)
        self.refresh_footer()
        self.avatar_btn.set_text(t.label)
        for w in (self.mode_btn, self.avatar_btn, self.send_btn,
                  self.run_btn, self.alt_btn):
            w.restyle(t)
        self.meter.restyle(t)
        self._tags()

    # -- window ----------------------------------------------------------
    def show_at(self, x: int, y: int):
        self.geometry(f"{W}x{H}+{x}+{y}")
        self.deiconify()
        self.lift()
        self.entry.focus_force()

    def show_centered(self):
        """The command bar: the same panel, top-centre of the screen the
        mouse is on, with the keyboard — from any app, via the hotkey."""
        from vb import hotkey
        self.update_idletasks()
        area = hotkey.work_area() or (0, 0, self.winfo_screenwidth(),
                                      self.winfo_screenheight())
        left, top, right, bottom = area
        x = left + (right - left - W) // 2
        y = top + int((bottom - top) * 0.18)
        self.geometry(f"{W}x{H}{x:+d}{y:+d}")
        self.deiconify()
        hotkey.focus(self)
        self.entry.focus_force()
        self.entry.select_range(0, "end")

    def hide(self):
        self.withdraw()
