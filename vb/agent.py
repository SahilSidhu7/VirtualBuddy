"""The bit in the middle: prompt in, work done, answer out.

There are two ways through here and the split matters, because one of them is
free and the other is not.

The fast path is the router: a cosine match against skill phrases, sub-
millisecond, no model involved. "what's using my cpu" is one skill and there is
nothing to think about, so nothing thinks about it. Manual mode proposes the
match and waits for a yes; auto mode runs it when the score is high enough;
dangerous skills always ask.

The slow path is the agent loop, and it is where anything real happens. A
request that no single skill covers, or that asks for two things, or that needs
one step's output to feed the next, goes to `vb.loop` — which calls the model
once per step and can write and run code. It costs model calls, so the fast
path keeps as much traffic off it as possible.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from vb import config, forge, loop, mcp, nlp, planner, progress, session, testlog, usage
from vb.planner import Plan
from vb.registry import Result
from vb.router import AUTO_THRESHOLD, Match, Router

# Below this, a single skill is a guess rather than a match, and the planner
# gets a look instead.
PLAN_THRESHOLD = 0.45
STRONG_MATCH = 0.80       # above this, one skill clearly covers it
# A tool the buddy wrote itself takes the request when it scores this well. A
# little stricter than a built-in skill: its phrases were written by a model
# from one example, so a near miss is likelier to be a different job.
LEARNED_THRESHOLD = 0.55

# "do X and then Y": one sentence, two jobs. The verb list has to be generous,
# because "open browser and start applying to jobs" is two jobs and the second
# verb is "start".
SECOND_VERB = (r"open|search|research|add|create|read|find|show|list|kill|start|"
               r"apply|applying|begin|send|write|save|download|install|play|"
               r"check|remind|delete|close|make|index|scan|summari[sz]e|tell")
MULTI_STEP = re.compile(
    rf"\b(and then|then also|after that|and also)\b"
    rf"|\band\b\s+(?:{SECOND_VERB})\b"
    rf"|,\s*(?:then\s+)?(?:{SECOND_VERB})\b"
    # "…, then count.txt with …": a comma or semicolon before "then" is a
    # sequence whatever word follows. Without this a three-step request went
    # to a single file skill and did only the first.
    rf"|[,;]\s*then\b", re.I)


def _looks_multi_step(prompt: str) -> bool:
    return bool(MULTI_STEP.search(prompt))


# The free path runs a skill only when it clearly owns the step: a score this
# high, this far clear of the runner-up. Below that the decider is asked.
FIT_SCORE = 0.72
FIT_GAP = 0.10

# A verb that means the opposite of the skill. Similarity cannot tell "open
# chrome" from "close chrome" well enough to act on it unasked.
_OPENING = re.compile(r"^\s*(?:please\s+)?(open|launch|start|run|show|go to)\b", re.I)
_CLOSING = re.compile(r"^\s*(?:please\s+)?(close|quit|kill|exit|stop|end|delete|remove|uninstall)\b", re.I)


def _verb_clash(step: str, skill_name: str) -> bool:
    name = skill_name.lower()
    closing_skill = any(w in name for w in ("kill", "close", "delete", "remove",
                                            "uninstall", "clear", "cancel", "recycle"))
    if _OPENING.match(step) and closing_skill:
        return True
    if _CLOSING.match(step) and name.startswith(("open", "launch", "install", "start")):
        return True
    return False


def _args_complete(skill, args: dict) -> bool:
    """Every argument the skill cannot do without has a value."""
    import inspect
    required = (skill.schema or {}).get("required") if skill.schema else None
    if required is None:
        try:
            params = inspect.signature(skill.run).parameters
        except (TypeError, ValueError):
            return True
        required = [n for n, p in params.items()
                    if p.default is inspect.Parameter.empty
                    and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)]
    return all(args.get(r) not in (None, "", [], {}) for r in required)


def _log(job) -> None:
    """Run a logging call, and never let it take the answer down with it.

    Same reasoning as `loop._after`: this is bookkeeping, it is worth less than
    the answer, and an exception on the way out of `run` would reach the panel
    as a failed request that had in fact succeeded.
    """
    try:
        job()
    except Exception:
        pass


@dataclass
class Turn:
    """One exchange. `pending` is set when we need the user to confirm."""
    prompt: str
    matches: list[Match] = field(default_factory=list)
    result: Result | None = None
    pending: Match | None = None
    auto: bool = False        # confident enough to run without being asked
    plan: "Plan | None" = None   # a multi-step answer, when one skill will not do
    task: bool = False        # this one needs the agent loop, not a single skill
    outcome: "loop.Outcome | None" = None
    resume: dict | None = None   # a parked task this turn continues

    @property
    def needs_confirm(self) -> bool:
        return self.pending is not None

    def describe(self) -> str:
        if not self.pending:
            return ""
        args = ", ".join(f"{k}={v!r}" for k, v in self.pending.slots.items() if v)
        return f"{self.pending.skill.name}({args})"


# How much of the conversation to carry forward. Six exchanges is enough for
# "open my downloads / delete the first one / no the other one" without letting
# a long session push the actual request out of the model's context.
HISTORY_TURNS = 6
# Each remembered answer is clipped: a directory listing or a research write-up
# is thousands of characters, and the follow-up only needs to know what was
# being discussed, not to re-read all of it.
HISTORY_ANSWER_CHARS = 600

# A message that only makes sense as a reply to the last one. Either it opens
# like a continuation ("and…", "what about…", "no, the other one"), or it
# points back at something already on screen ("that", "the first one",
# "them", "do it again"). These carry no subject of their own, so the router
# scores them as noise — they have to go to the loop with the history attached.
_FOLLOWUP = re.compile(
    r"^\s*(and|also|then|or|but|what about|how about|no[, ]|actually|"
    r"instead|plus|again)\b"
    r"|\b(that one|this one|the (first|second|third|last|next|other|same) one|"
    r"those|them|it|do it again|the same|that file|that folder)\b",
    re.I)


# "continue" after a task stopped short picks it up where it stopped.
_CONTINUE = re.compile(r"^\s*(continue|keep going|carry on|go on|resume|finish it|"
                       r"finish (the|that) task|continue (the|that) task|do the rest)"
                       r"\b[\s.!]*$", re.I)


_BUILD = re.compile(
    r"\b(create|build|make|scaffold|set up|setup|start|write|code|develop|add|implement|"
    r"refactor|fix|debug|deploy)\b.{0,60}?"
    r"\b(project|app|application|website|web ?site|landing page|api|backend|frontend|"
    r"server|component|page|endpoint|script|cli|bot|extension|feature|bug|tests?|"
    r"repo|database schema|research paper|paper|report|essay|readme|docs)\b"
    r"|\b(react|next\.?js|vue|svelte|vite|node|express|django|flask|fastapi|"
    r"typescript|tailwind|electron|flutter)\b", re.I)


def _looks_like_build(prompt: str) -> bool:
    return bool(_BUILD.search(prompt))


_FOLDER = re.compile(r"[A-Za-z]:[\\/][^\"'<>|\n]*|~[\\/][^\"'<>|\n]*", re.I)
# Where a path in a sentence ends: punctuation followed by a space, or a word
# that starts the rest of the sentence. Spaces alone do not end it — folder
# names like "C:/Users/Sahil Sidhu/dev" have them.
_PATH_END = re.compile(r"[,;:!?](?:\s|$)|\.(?:\s|$)|\s+(?:folder|directory|and|then|with|"
                       r"called|named|using|to|for|create|write|make|build|add|put|"
                       r"save|run|that|which)\b", re.I)


def _named_folder(prompt: str) -> str:
    """The absolute folder a build request names, '' if none. A path to a
    file (it has an extension) means the folder it is in."""
    found = _FOLDER.search(prompt)
    if not found:
        return ""
    path = found.group(0)
    end = _PATH_END.search(path)
    path = (path[:end.start()] if end else path).strip().rstrip("\\/.,")
    from pathlib import Path as _P
    p = _P(os.path.expanduser(path))
    return str(p.parent if p.suffix and not p.is_dir() else p)


def _budget() -> dict:
    """Steps and wall clock for one request, from config."""
    steps = int(config.get("task_steps") or loop.MAX_STEPS)
    minutes = float(config.get("task_minutes") or loop.MAX_SECONDS / 60)
    return {"max_steps": steps, "deadline": time.time() + minutes * 60}


def _looks_like_followup(prompt: str) -> bool:
    # Long sentences carry their own subject; the short ones are the ones that
    # lean on what came before. The length guard stops "and then generate a
    # full report on…" — a complete request that happens to start with "and" —
    # from being treated as a bare reference.
    return len(prompt.split()) <= 8 and bool(_FOLLOWUP.search(prompt))


class Agent:
    def __init__(self, router: Router | None = None, persist: bool = True):
        self.router = router or Router()
        self.last: Turn | None = None
        # The conversation. The desktop's is kept on disk (`vb.session`) until
        # the user asks for a new one: "the project" an hour later, or after
        # a restart, should still mean the same project. An Agent built with
        # persist=False keeps its own, in memory.
        self.persist = persist
        self._history: list[dict] = []
        # A block saved in the background has to become routable without a
        # restart, or "faster next time" would mean "faster next launch".
        mcp.on_change(self.router._build)

    @property
    def history(self) -> list[dict]:
        return session.history() if self.persist else list(self._history)

    def _remember(self, prompt: str, result: "Result | None") -> None:
        """Add one completed exchange to the conversation."""
        if not result or not (result.text or "").strip():
            return
        if self.persist:
            data = getattr(result, "data", None)
            steps = [s.describe(60) for s in getattr(data, "steps", None) or []]
            session.remember(prompt, result.text, steps=steps,
                             tokens=usage.request()["total"])
            return
        answer = " ".join(result.text.split())[:HISTORY_ANSWER_CHARS]
        self._history += [{"role": "user", "content": prompt},
                          {"role": "assistant", "content": answer}]
        # Kept in whole exchanges, so a truncation never leaves a dangling
        # question with no answer or an answer with no question.
        extra = len(self._history) - HISTORY_TURNS * 2
        if extra > 0:
            self._history = self._history[extra:]

    def cancel(self) -> None:
        """Stop the running task at its next step."""
        loop.CANCEL.set()

    def forget_conversation(self) -> None:
        """A new session: conversation, working folder, unfinished task."""
        if self.persist:
            session.new()
        self._history = []

    # -- routing ---------------------------------------------------------
    def handle(self, prompt: str, on_progress=None) -> Turn:
        usage.begin()
        turn = Turn(prompt=prompt, matches=self.router.rank(prompt, top=3))

        parked = session.unfinished() if self.persist else None
        if parked and _CONTINUE.match(prompt):
            turn.task, turn.resume, turn.auto = True, parked, True
            turn.matches = []
            self.last = turn
            return turn

        # One skill is the common case. When nothing matches well, or the
        # sentence asks for two things, hand it to the planner instead of
        # forcing the request through the nearest single skill.
        best_score = turn.matches[0].score if turn.matches else 0.0
        # A sentence with two verbs gets planned even when one skill scores
        # well, because scoring well on half a request is the failure mode:
        # "open browser and start applying to jobs" matched open_app at 0.61
        # and would have opened a browser and stopped there.
        # A follow-up leans on the last answer, which only the loop can see.
        # It goes there even when a skill scored well, because the fast path
        # runs a skill with no memory of the conversation — "delete the first
        # one" would match delete_file and then have nothing to delete.
        followup = bool(self.history) and _looks_like_followup(prompt)

        # NLP first: free. Greetings get a canned reply, and the request is
        # split into the actions it asks for.
        parsed = nlp.parse(prompt)
        if parsed.smalltalk and not followup:
            turn.matches = []
            turn.result = Result(text=parsed.smalltalk)
            self._remember(prompt, turn.result)
            self.last = turn
            return turn

        # Building something is never one skill. "Create a react project
        # called shop in C:/dev" matched make_folder and made an empty folder;
        # a coding or writing job goes to the loop, which can scaffold, edit,
        # build and check its work.
        if _looks_like_build(prompt) and loop.available()[0]:
            turn.task, turn.auto = True, config.get("mode") == "auto"
            # A folder named in the request becomes the working folder before
            # the loop starts. Asked to call use_folder, the model mostly
            # cd'ed in each command instead, so the session never learned
            # where the project was and every later edit asked permission.
            folder = _named_folder(prompt)
            if folder and self.persist:
                session.set_cwd(folder)
            self.last = turn
            return turn

        # Each step whose skill clearly fits — high score, clear of the
        # runner-up, every required argument read from the text — runs with
        # no model at all. "open youtube and search for X" used to match
        # open_site for the whole sentence, open the home page and silently
        # drop the search; now it is one step, a search on youtube, and
        # "open spotify and set volume to 30" is two steps that both run.
        multi = len(parsed.steps) > 1
        if not followup:
            fits = [self._fit(step) for step in parsed.steps]
            if fits and all(fits):
                return self._fast(turn, fits)

        # The decider: the fast model reads the request with the router's best
        # candidates in front of it and picks one with its arguments filled
        # in, or hands the job to the loop, or answers a plain question. It
        # is why "open youtube" opens youtube.com instead of searching for
        # the word. If it fails, the router's own choice below stands.
        # Never for several steps: it picks one skill, and one skill for a
        # two-part request is how the second part got dropped.
        if not followup and not multi and config.get("smart_routing", True) \
                and loop.available()[0]:
            decided = self._decide(turn, prompt, on_progress)
            if decided:
                return decided

        # A tool the buddy wrote for exactly this job: one model call to read
        # the arguments and one script, instead of the whole loop. It runs
        # without asking unless it can change something.
        top = turn.matches[0] if turn.matches else None
        # A building block can match a request word for word ("find duplicate
        # files") and hand back raw data, while the recipe made from the same
        # task scores a shade lower and writes an answer. When a recipe is that
        # close, the person gets the recipe.
        if top and "block" in top.skill.tags:
            recipe = next((m for m in turn.matches[1:] if "recipe" in m.skill.tags
                           and m.score >= top.score - 0.15), None)
            if recipe:
                turn.matches.remove(recipe)
                turn.matches.insert(0, recipe)
                top = recipe
        if (top and "learned" in top.skill.tags and top.score >= LEARNED_THRESHOLD
                and not followup and not multi and not _looks_multi_step(prompt)):
            turn.auto = not top.skill.danger
            turn.pending = top
            self.last = turn
            return turn

        # A skill built for a two-verb sentence ("open brave and search for
        # X") owns that sentence when its trigger fired; splitting it into
        # two jobs sent it to the loop, which reached for a hidden browser.
        compound = (top is not None and "compound" in top.skill.tags
                    and top.score >= AUTO_THRESHOLD)
        if followup or ((multi or _looks_multi_step(prompt)) and not compound) \
                or best_score < PLAN_THRESHOLD:
            ready, why = loop.available()
            if ready:
                # Hand it to the loop. Routing stays cheap: nothing is asked of
                # the model here, because deciding to think is not thinking.
                turn.task = True
                turn.auto = config.get("mode") == "auto"
                self.last = turn
                return turn

            # No model at all. The planner cannot help either, but it produces
            # the message explaining what is missing.
            with progress.listening(on_progress):
                if on_progress:
                    on_progress("Working out how to do that…")
                plan = planner.plan(prompt)
            if plan.steps and (len(plan.steps) > 1 or not turn.matches):
                turn.plan = plan
                self.last = turn
                return turn
            if not turn.matches:
                turn.result = Result.fail(
                    "I don't have a skill for that yet.",
                    plan.cannot or plan.note or why
                    or "Try: research …, where did i put …, what's using my cpu")
                self.last = turn
                return turn

        top = turn.matches[0]
        # Routing decides; running is the caller's job. Deciding here used to
        # mean auto mode executed on whatever thread asked, which froze the UI
        # for the whole of a slow skill.
        turn.auto = (config.get("mode") == "auto"
                     and top.score >= AUTO_THRESHOLD
                     and not top.skill.danger)
        turn.pending = top
        self.last = turn
        return turn

    # -- the free path -----------------------------------------------------
    def _fit(self, step: str) -> Match | None:
        """The skill that clearly does this one step, with its arguments, or
        None when it takes judgement (the decider) or work (the loop)."""
        found = nlp.site_search(step)
        if found:
            from vb.registry import get
            skill = get("search_site")
            if skill:
                return Match(skill=skill, score=1.0,
                             slots={"site": found[0], "query": found[1]})
        ranked = self.router.rank(step, top=3)
        if not ranked:
            return None
        top = ranked[0]
        if top.score < FIT_SCORE:
            return None
        if len(ranked) > 1 and top.score - ranked[1].score < FIT_GAP:
            return None
        if _verb_clash(step, top.skill.name):
            return None
        args = dict(top.slots or {})
        if "_prompt" in args or not _args_complete(top.skill, args):
            return None                       # the arguments need reading
        from vb import decider
        if decider._bad_folder(args):
            return None
        return Match(skill=top.skill, score=top.score, slots=args)

    def _fast(self, turn: Turn, fits: list[Match]) -> Turn:
        auto = config.get("mode") == "auto"
        if len(fits) == 1:
            match = fits[0]
            turn.matches = [match] + [m for m in turn.matches
                                      if m.skill.name != match.skill.name][:2]
            turn.pending = match
            turn.auto = auto and not match.skill.danger
        else:
            turn.matches = []
            turn.plan = Plan(steps=[planner.Step(skill=m.skill, args=m.slots)
                                    for m in fits])
            turn.auto = auto and not any(m.skill.danger for m in fits)
        self.last = turn
        return turn

    def _decide(self, turn: Turn, prompt: str, on_progress=None) -> Turn | None:
        """Ask the decider; turn its answer into a Turn, or None to fall back."""
        from vb import decider
        candidates = self.router.rank(prompt, top=decider.CANDIDATES, slots=False)
        try:
            decision = decider.decide(prompt, candidates, self.history)
        except Exception:
            decision = None
        if not decision:
            return None
        if decision.action == "loop":
            turn.task, turn.auto = True, config.get("mode") == "auto"
        elif decision.action == "answer":
            turn.result = Result(text=decision.text)
            self._remember(prompt, turn.result)
        else:
            chosen = next((m for m in candidates if m.skill.name == decision.skill), None)
            if chosen is None:
                # One of the always-offered skills (web_search, open_site…)
                # that the router had not ranked.
                from vb.registry import get
                skill = get(decision.skill)
                if not skill:
                    return None
                chosen = Match(skill=skill, score=0.0, slots={})
            args = dict(decision.args)
            required = (chosen.skill.schema or {}).get("required") or []
            if not args or any(r not in args for r in required):
                # The model left out what the skill needs; let the skill's own
                # extraction read the request, and keep what the model gave.
                try:
                    args = {**(chosen.skill.extract(prompt) or {}), **args}
                except Exception:
                    pass
            # The model's arguments, and a score that reflects it chose this.
            match = Match(skill=chosen.skill, score=max(chosen.score, AUTO_THRESHOLD),
                          slots=args)
            turn.matches = [match] + [m for m in turn.matches
                                      if m.skill.name != match.skill.name][:2]
            turn.pending = match
            turn.auto = config.get("mode") == "auto" and not match.skill.danger
        self.last = turn
        return turn

    # -- execution -------------------------------------------------------
    def run(self, match: Match, on_progress=None, question: str = "") -> Result:
        started = time.time()
        try:
            with progress.listening(on_progress):
                out = match.skill.run(**match.slots)
        except TypeError as exc:           # slot names out of step with the function
            out = Result.fail(f"{match.skill.name} couldn't accept those arguments.",
                              str(exc))
        except Exception as exc:
            out = Result.fail(f"{match.skill.name} failed.",
                              f"{type(exc).__name__}: {exc}")
        if not isinstance(out, Result):
            out = Result(text=str(out))
        if "recipe" in match.skill.tags:
            forge.record_use(match.skill.name, out.ok)
        if not out.ok and "learned" in match.skill.tags and question:
            # The quick way failed, so do it the slow way rather than hand the
            # user an error. The failure is already counted against the tool;
            # three of them and it is retired.
            with progress.listening(on_progress):
                progress.say("My shortcut did not work — working it out properly…")
                outcome = loop.run(question, history=self.history, **_budget())
            out = outcome.as_result()
        # The fast path answers most requests, and until now it recorded
        # nothing at all — so a testing session showed only the questions that
        # happened to need the model. Deliberately kept out of `traces`: the
        # router chose this skill by cosine similarity, and a training set that
        # calls that a model decision teaches the model to guess tools.
        _log(lambda: testlog.record_skill(question or match.slots.get("_prompt", ""),
                                          match.skill.name, match.slots, out,
                                          time.time() - started))
        return out

    def run_plan(self, turn: Turn, on_progress=None) -> Result:
        """Run a plan's steps in order, reporting which one is going.

        A failed step stops the run: the later steps were chosen assuming the
        earlier ones worked.
        """
        plan = turn.plan
        if not plan or not plan.steps:
            return Result.fail("Nothing to run.")
        lines, data = [], []
        for i, step in enumerate(plan.steps, start=1):
            if on_progress:
                on_progress(f"Step {i} of {len(plan.steps)}: {step.describe()}")
            match = Match(skill=step.skill, score=1.0, slots=step.args)
            res = self.run(match, on_progress=on_progress,
                           question=turn.prompt)
            data.append(res)
            head = (res.text or "").strip()
            lines.append(f"{i}. {step.describe()}\n{head}")
            if not res.ok:
                lines.append(f"\nStopped after step {i}.")
                break
        detail = " ".join(x for x in (plan.cannot, plan.note) if x)
        turn.result = Result(ok=True, text="\n\n".join(lines), detail=detail,
                             data=data)
        self._remember(turn.prompt, turn.result)
        return turn.result

    def run_task(self, turn: Turn, approve: Callable[[str, dict, str], bool] | None = None,
                 on_progress=None,
                 extend: Callable[[int, float], bool] | None = None) -> Result:
        """Work the request with the agent loop.

        `approve` is asked before anything irreversible: it gets the tool name,
        its arguments and a plain sentence about why it is being asked. Passing
        None means every such call is declined, which is the right default for
        anything running unattended.
        """
        with progress.listening(on_progress):
            outcome = loop.run(turn.prompt, approve=approve,
                               history=self.history, resume=turn.resume,
                               extend=extend, **_budget())
        turn.outcome = outcome
        turn.result = outcome.as_result()
        self.last = turn
        self._remember(turn.prompt, turn.result)
        return turn.result

    def confirm(self, turn: Turn | None = None, choice: int = 0,
                on_progress=None) -> Result:
        """Run the pending match (or the nth alternative the UI offered)."""
        turn = turn or self.last
        if not turn or not turn.matches:
            return Result.fail("Nothing to run.")
        match = turn.matches[min(choice, len(turn.matches) - 1)]
        turn.pending = None
        turn.result = self.run(match, on_progress=on_progress,
                               question=turn.prompt)
        self._remember(turn.prompt, turn.result)
        return turn.result
