# VirtualBuddy

A small companion that lives on your desktop and runs prebuilt skills. Type or
talk to it, it finds the skill that matches, and either shows you the match or
just runs it.

Press **Alt+Shift+Space** from any app and ask. It works on your files, your
system and your browser, researches the web with cited sources, and answers
questions — and it **grows**: when you ask for something new it works it out
the long way, then offers to keep the reusable parts as small building blocks,
so the next request like it is one quick step. The brain is NVIDIA's free API
(build.nvidia.com), so no graphics card is needed.

75 built-in blocks across files, system, browser and automation are listed in
[TASKS.md](TASKS.md), each with its own test.

```
you › research the best budget monitors
→ research(topic='best budget monitors')   [0.62]     Run  /  Other
```

## Install

**Windows:** download
[VirtualBuddy-Setup.exe](https://github.com/SahilSidhu7/VirtualBuddy/releases/latest/download/VirtualBuddy-Setup.exe)
and double-click it. 29MB, no admin rights, and setup offers to start it when
you sign in. There is also a
[portable zip](https://github.com/SahilSidhu7/VirtualBuddy/releases/latest/download/VirtualBuddy-portable.zip)
if you would rather it wrote nothing outside its own folder.

**From source, any OS:**

```bash
git clone https://github.com/SahilSidhu7/VirtualBuddy
cd VirtualBuddy
pip install -r requirements.txt
python run.py
```

The buddy appears in the bottom-right of your screen. Click it to open the
chat, drag it anywhere, right-click for the menu. **Alt+Shift+Space** opens
the command bar instead: one line, top-centre of the screen, from any app.
Type a command and press Enter. A sign beside it shows where things are, a
spinning ring while it works (with the current step and a clock), a green
check with the answer's first line when it is done, a red cross if it
failed, and a ? when it needs your yes (an empty Enter answers it). Esc
closes the bar; the work carries on and lands in the chat.

`python run.py --cli` gives you the same thing in a terminal, and
`python run.py --selftest` checks an install without opening a window.

### Updates

It checks GitHub for a new release when it starts and once a day. Right click
the buddy and use **Updates: ask / auto / off** to choose: *ask* (the default)
offers the new version with an Install button, *auto* installs it quietly and
restarts, *off* never checks. **Check for updates** in the same menu, or asking
"update yourself", works in every mode. The installer is checked against the
SHA-256 digest GitHub publishes for it before it runs.

### Starting with Windows

Tick the box during setup, or right-click your buddy and choose **Start with
Windows** at any time. It is a shortcut in your Startup folder: visible in
Explorer, deletable by hand, nothing written to the registry.

## How it works

Every skill declares the phrasings it answers to. At startup those phrases are
turned into vectors with hashed word and character n-grams (`vb/textvec.py`) —
no model download, no network, sub-millisecond. Your prompt is scored against
them by cosine similarity, and the best skill wins.

* **Manual mode** shows you the match, its confidence, and the arguments it
  pulled out of your sentence. Nothing runs until you say so.
* **Auto mode** runs the top match when it scores above `0.45`. Skills marked
  dangerous still ask.

### More than one thing at a time

"Open the browser and start applying to the best jobs" is two jobs, and routing
it to one skill gets you half of it. When a sentence has two verbs, or nothing
matches well, the model turns it into a plan of skills that actually exist, with
arguments it can actually fill. You see the steps before anything runs.

```
2 steps                                    [ No thanks ] [ Run all ]
  1. web search (query=best jobs available)
  2. open site (url=…)
What I cannot do: I can find and open the pages, but I cannot sign in, fill in
an application or pay for anything. That part is yours.
```

That last line is not the model being modest, it is a rule: requests that
mention applying, signing in, checkout or payment always get it.

The model proposes, you approve, the agent runs. It never executes anything
itself, and a step whose argument would have been "the first result" is dropped
rather than run with those words, because steps do not yet pass results to each
other.

Arguments come from `vb/slots.py`: strip the words that made the skill match,
keep what is left. `open spotify` gives `target=spotify`, `search the web for
tide times` gives `query=tide times`.

Similarity alone can't separate skills that share vocabulary — "open my
downloads" and "what's in my downloads" are one word apart and mean different
things. So a skill can also declare `triggers`: regexes that give it away.
Matching one adds a bounded bonus (max +0.34) to the cosine score, never enough
to win on keywords alone.

## The web layer

Two tiers, and the cheap one runs first.

| Tier | What it is | When it runs |
|---|---|---|
| HTTP | `httpx` + `trafilatura` extraction | always tried first, a few hundred ms |
| Browser | Playwright Chromium | page was blocked, or rendered nothing |

Chromium is a ~150MB download, so it is never fetched until a page actually
needs it. Search goes through DuckDuckGo's HTML endpoint with a SearXNG
fallback: no key, no quota.

## Your PC as a graph

Say **index my pc** once. The buddy walks your own folders (Desktop, Documents,
Downloads, Pictures, Videos, Music, and any project folders it finds) and stores
them in `~/.virtualbuddy/pc.db` as nodes and `contains` edges. Machine-generated
folders — `node_modules`, `.git`, `AppData`, `Windows`, `Program Files` — are
skipped, so the index stays about your stuff.

On this machine that's 48,000 files in under 3 seconds. Re-running is a diff:
new files are added, deleted ones are dropped.

Then you can ask:

```
where did i put my resume          what's eating my disk space
what's in my downloads             what did i work on today
how many pdfs do i have            what's on my pc
```

Lookups are FTS5 for candidates, then textvec to rank them by meaning, so
"holiday photos" finds a folder called `Goa 2024` if the words line up.

### Writing files

`create a file called notes.txt on my desktop saying remember the milk`, `add a
line to notes.txt saying call mum`, `in notes.txt replace monday with tuesday`.

Three rules the buddy will not break: it never writes inside Windows, Program
Files or ProgramData; it never overwrites an existing file unless you say
"overwrite"; and it will not append text to a non-text file. Moving and deleting
always ask first, and deleting goes to the Recycle Bin.

When you give a bare filename, it's matched against the graph — but only by
exact name, never fuzzily. A fuzzy match is right for *find my tax pdf* and
catastrophic for *append this to X*.

## The model

VirtualBuddy uses NVIDIA's free, OpenAI-compatible API. Get a key at
[build.nvidia.com](https://build.nvidia.com) (it starts with `nvapi-`) and
paste it into the window that appears on first run. It is saved to
`~/.virtualbuddy/.env` and nowhere else. You can also set `NVIDIA_API_KEY` in
the environment.

Each tier is a list, tried in order, because which models answer on the free
tier changes: a model that 404s for your account is skipped for the session,
and one that is rate limited or slow hands over to the next.

| Tier | Default models | Used for |
|---|---|---|
| work | `nemotron-3-ultra-550b`, `gpt-oss-20b`, `nemotron-3.5-lightning-30b` | the agent loop, writing tools, research write-ups |
| fast | `nemotron-3.5-lightning-30b`, `gpt-oss-20b` | the critic, reading a tool's arguments |
| vision | `nemotron-3.5-super-vl-120b` | "what is on my screen" |
| embed | `nemotron-3.5-embed-1b` | memory search |

Override with `work_models`, `fast_models`, `vision_model`, `embed_model` in
`~/.virtualbuddy/config.json`, or `/model` in `python run.py --cli`.

Without a key you can still run everything local (files, processes, the file
graph), but web answers degrade to scraped page text, and the buddy says so.

## How it decides

The model is the last resort, not the first step. Each request goes through
four stages, and most stop at the second:

1. **NLP, no model** (`vb/nlp.py`). The request is split into the actions it
   asks for ("open spotify and set volume to 30" is two), steps that refine
   each other merge ("open youtube and search for X" is one search *on*
   youtube), greetings get a canned reply, and times, folders, numbers and
   on/off are read straight from the text.
2. **Skill fit, no model.** The router scores every skill against each step.
   A step whose skill clearly wins (score ≥ 0.72, 0.10 clear of the runner-up,
   no opposite verb) and whose required arguments were all read in stage 1
   runs directly. Several such steps run as a plan, in order.
3. **The decider, one small call** (~350 tokens). When the fit is unsure, the
   fast model sees the top four candidates (plus web search, and open/search
   skills when the verb calls for them) and picks one with its arguments, says
   it needs the agent, or answers a short question.
4. **The agent loop**, for work no skill covers. When it solves something new,
   it offers to save the steps as a skill, so the same request takes the free
   path next time.

Searching a site is one URL: "search for lofi beats on youtube", "play X on
spotify" and "search amazon for usb c cable" open the results page in your
default browser. On a fixed set of 20 everyday commands, 16 need no model
call at all; routing averages about 80 tokens per request (it was about 690).
`tools/nlptest.py` checks the free path, `tools/decidertest.py` the decider,
and `tools/tokenbench.py` measures real token use.

**The loop is lean.** It sends the chat summary plus the last three
exchanges, not forty messages. Tool output older than two steps shrinks to a
short head. It offers eight core tools plus the three best matches; the rest
are found with `search_tools`. Code guidance goes in only for code requests.
The model reasons on the first turn and stays terse after it, and the model
judge checks only runs longer than three steps. A request stops at
`token_budget` (40k) and "continue" carries on. Read-only tasks went from 67k
to about 33k tokens.

## Chats, projects and long tasks

**Every chat is kept** (`~/.virtualbuddy/chats/`), across restarts. ☰ lists
them, with search, rename, delete and export to Markdown. **+ New** starts
another chat; the old one stays. The window shows the whole conversation, not
just the last answer. Each answer has its steps (click to see them), a copy
link, the time it took and the tokens it used. Older turns are folded into a
summary for the model, but the full text stays on disk.

**It works like a chat tool.** Enter sends and Shift+Enter starts a new line.
↑/↓ recall earlier prompts. **Stop** ends a running task at its next step.
Drag the ◢ corner to resize. Slash commands: `/new /chats /folder /approvals
/tokens /export /stop /help`. A file edit that needs a yes shows a diff.

**It has a working folder.** "Create a react project called shop in
C:/dev" makes C:/dev the folder later requests run in: "add an About page",
"now build it" and "run the tests" all happen there. Writing inside a folder
you chose does not ask; deleting still does. Without one it works across the
whole PC. Each chat has its own. "Work in C:/x" and "what folder are we in"
manage it, and the bottom-left 📁 chip shows it: click to pick a folder,
right-click for the whole PC.

**It asks as much as you want.** The chip beside it cycles: *asks first*
(every risky step), *edits allowed* (writing, editing, moving files anywhere
go through; deleting, installing and shelling out still ask), *allows all*
(nothing asks; refused commands stay refused). The approval dialog also has
"don't ask again". Config: `approvals`, `always_allow`.

**It codes.** Scaffolding (`npm create vite`, `npx`, `pip`, `git`), reading
code by line range, searching a project, editing with exact replacements,
running builds and tests and reading their output, and running dev servers
in the background (a command that never exits is moved there automatically).

**Long tasks do not get lost.** A request gets 30 steps and 15 minutes
(`task_steps`, `task_minutes` in the config). Reaching either limit does not
end it: it asks **Keep going** or **Stop here**. Keep going gives it the same
budget again, as many times as you like. Stop here (or no answer in three
minutes) keeps everything done so far, and **Continue** — or just saying
"continue" — picks up exactly where it stopped.

**Research for decisions.** "Write a research paper on indie SaaS pricing in
C:/docs" runs two rounds of searching (the second aimed at what the first left
open) and writes a cited Markdown report: summary, findings, options compared,
risks, a recommendation, open questions.

## Growing: blocks it writes for itself, with your yes

What the buddy can do is a library of small, general Python functions —
**blocks** — like `list_files(folder, pattern)`, `file_hash(path)`,
`set_volume(percent)`, `browser_click(text)`. Tasks are compositions of blocks,
so the code for "hash a file" is written once and reused by "find duplicates",
"verify a backup" and whatever comes next. Scripts the agent writes import them
with `from vblib import ...`.

When a request needs something no block covers, the loop works it out, and
then the forge:

1. proposes **new blocks** for the parts that are missing (it is shown the
   existing library first, so it reuses rather than rewrites) and a **recipe**,
   the whole task as one function;
2. **tests** each new block in the sandbox against temporary files only, and
   re-runs the recipe to check it reproduces the answer;
3. **asks you**: *"I worked out 1 new building block (find_duplicate_files) and
   a shortcut for this task. Save them?"* Only **Save** writes anything.

Measured: finding duplicates took 26.9s through the loop; after Save, the same
request on another folder took 2.9s through the recipe.

Saved blocks live in `~/.virtualbuddy/library/` as ordinary Python files you
can read, edit or delete. A recipe that fails three times is retired. Ask
"make a tool that …" to build one on purpose, "what tools have you made" to see
them, "forget the tool …" to drop one.

## Small core, MCP servers

The app itself is the panel, the router, the agent loop and memory. What it
*does* lives in five MCP servers — `files`, `system`, `web`, `automation` and
`library` — each its own process (`VirtualBuddy.exe --mcp files`), so a slow
research run never blocks the rest, and any MCP client (Claude Desktop, Cursor)
can use them too:

```json
{"command": "C:/Users/you/AppData/Local/Programs/VirtualBuddy/VirtualBuddy.exe",
 "args": ["--mcp", "library"]}
```

With over a hundred tools, sending every schema on every turn would cost three
times the tokens and make the choice worse. So every tool is **deferred**
(OpenAI's tool-search pattern): the router's n-grams and NVIDIA embeddings score
them against the request, the best five are offered, and the model can call
`search_tools` to load more mid-task. Measured on four live requests: 24.9k
prompt tokens against 67.3k with every tool offered.

## Progress, not spinners

A skill that reads four websites takes a few seconds, and a silent window looks
broken. Skills report what they are doing through `vb/progress.py`, and the
panel shows the current step plus a running clock:

```
research
Reading 2 of 4: circuitlabs.net
6s
```

Work runs on a worker thread in both manual and auto mode, so the window stays
responsive and the buddy keeps animating while it happens.

Adding progress to a skill is one call, with no change to its signature:

```python
from vb import progress

progress.say("Searching…")
```

## Voice (later)

`vb/voice.py` does offline speech-to-text via Vosk and works, but the setup is
a chore and the buddy cannot answer out loud yet, so the button is not in the
app. It comes back when it is one click and two-way. Text is the supported way
to talk to it today.

## Skills

**Web**

| Skill | Does |
|---|---|
| `web_search` | search the web, list results with links |
| `research` | read several sources on a topic and write it up |
| `read_page` | fetch one page and give back its text |
| `extract_links` | list every link on a page |

**Your PC**

| Skill | Does |
|---|---|
| `index_pc` | scan your folders into the graph |
| `find_file` | find a file or folder anywhere |
| `whats_in` | list what's inside a folder |
| `disk_hogs` | biggest files and heaviest folders |
| `recent_files` | what you changed recently |
| `pc_summary` | totals and a breakdown by file type |

**Files**

| Skill | Does |
|---|---|
| `create_folder` / `create_file` | make things |
| `read_file` | show a text file |
| `edit_file` | append a line, or replace text |
| `move_file` | move or rename (asks first) |
| `delete_file` | send to the recycle bin (asks first) |

**Task manager**

| Skill | Does |
|---|---|
| `running_apps` | what's running, CPU and memory per app |
| `kill_app` | close a program (asks first) |
| `pc_health` | battery, disk space, uptime |
| `add_task` / `list_tasks` / `complete_task` | personal to-do list |

**Apps**

| Skill | Does |
|---|---|
| `open_app` | launch an installed application |
| `open_site` | open a website |
| `search_site` | search inside a site (YouTube, Spotify, Amazon, GitHub…) |
| `open_folder` | open a folder |

### Adding one

Drop a module in `vb/skills/`. It is picked up at startup.

```python
from vb import slots
from vb.registry import Result, skill

@skill("say_hello",
       "Greet someone by name",
       ["say hello to priya", "greet my friend"],
       slots=lambda text: {"name": slots.after(text, ("hello", "greet"))})
def say_hello(name: str = "", **_) -> Result:
    return Result(text=f"Hello, {name or 'you'}.")
```

`phrases` is what the router matches against, so write them the way you would
actually say them. Set `danger=True` on anything irreversible and it will ask
first even in auto mode.

## Layout

```
vb/
  router.py     semantic search over the skill list
  registry.py   the @skill decorator and discovery
  slots.py      pulling arguments out of a sentence
  agent.py      route, confirm, run
  nlp.py        steps, site searches, times and arguments, read with no model
  decider.py    the quick model call that picks a skill when the fit is unsure
  usage.py      tokens spent per request, per chat and per day
  provider.py   NVIDIA API client: model chains, embeddings, vision
  llm.py        one-shot questions on top of it
  forge.py      proposes, tests and (on Save) keeps new blocks
  library/      the shipped blocks: files, system, web, automation
  servers/      the MCP servers the capabilities run in
  mcp.py        the MCP client; mcpserver.py is the server side
  toolindex.py  tool search: which few tools a request is shown
  hotkey.py     the global Alt+Shift+Space shortcut
  voice.py      optional offline speech input
  web/          search, tiered fetch, extraction
  pc/           the file graph, and guarded file editing
  skills/       the skills themselves
  ui/           desktop sprite and command panel
tools/routetest.py   route-only self test (never executes skills)
tools/tasktest.py    every block's own test, in the sandbox
vblib.py             `from vblib import ...` for the agent's scripts
```

## Project report

[report/virtualbuddy_final_report.pdf](report/virtualbuddy_final_report.pdf)
(IEEE format, 4 pages) covers the design, the modules, the test results and
the measurements. The LaTeX source is next to it.

## Testing

```bash
python tools/routetest.py
python tools/tasktest.py --ci
```

`tasktest` runs each block's own test against temporary files (and a headless
browser on a local page) — never your real files. `--ci` skips the ones that
need a desktop, speakers or Wi-Fi; run it without `--ci` on a real machine.

93 phrasings, 60 declared and 33 deliberately unseen. The unseen ones are the
point: a declared phrase scores 1.00 and proves nothing.

Routing is checked, execution is not. This suite must never launch an app, open
a window, or write a file as a side effect of a test run — `kill_app` and
`delete_file` are real.
