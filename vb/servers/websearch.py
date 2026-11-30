"""Searching and reading the web."""
from __future__ import annotations

from pathlib import Path

import re

from concurrent.futures import ThreadPoolExecutor

from vb import llm, progress, slots
from vb.registry import Result, skill
from vb.web import fetch, search


def _host(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url).netloc.replace("www.", "") or url


def _no_model_note(pages) -> str:
    """What to say when there is no model to write the answer.

    Dumping the scraped text was the old behaviour and it is worse than
    useless: the user asked a question and got a wall of website. Say plainly
    that the model is missing, and give the openings so the sources are still
    usable.
    """
    why = llm.last_error() or llm.status()["message"]
    lines = [f"I read {len(pages)} pages but cannot write them up: {why}",
             "Add an NVIDIA API key and this becomes an answer.",
             ""]
    for page in pages:
        lines.append(f"**{page.title}** — {_host(page.url)}")
        lines.append(page.summary(280))
        lines.append("")
    return "\n".join(lines)

SEARCH_VERBS = ("search", "google", "find", "look", "lookup", "duckduckgo", "web")
READ_VERBS = ("read", "open", "fetch", "scrape", "get", "summarise", "summarize")


def _search_slots(text: str) -> dict:
    return {"query": slots.query_of(text, SEARCH_VERBS),
            "limit": slots.count(text, 6)}


@skill(
    "web_search",
    "Search the web and list the top results with links",
    ["search the web for python tutorials", "google best budget laptops",
     "google the weather", "look up who won the match", "look this up online",
     "find articles about sleep", "search for something", "what is the price of"],
    slots=_search_slots, tags=["web"],
    triggers=[r"\b(google|search|look up|dig up)\b", r"\bon the (web|internet)\b",
              r"\b(find|show me)\b.{0,20}\barticles?\b"],
)
def web_search(query: str = "", limit: int = 6, **_) -> Result:
    if not query:
        return Result.fail("Nothing to search for.", "Try: search the web for <topic>")
    progress.say(f"Searching for “{query}”…")
    hits = search.search(query, limit=min(int(limit or 6), 10))
    if not hits:
        return Result.fail("No results came back.", "Search engines may be blocking us.")
    body = "\n\n".join(h.line(i) for i, h in enumerate(hits, 1))
    return Result(text=f"Top results for “{query}”:\n\n{body}", data=hits)


def _read_slots(text: str) -> dict:
    return {"url": slots.first_url(text), "topic": slots.query_of(text, READ_VERBS)}


@skill(
    "read_page",
    "Open a web page and give back its readable text",
    ["read this page", "read this link", "summarise this article link", "summarise this link",
     "what does this article say", "scrape the text from that link",
     "read that link and tell me what's on it", "give me the gist of this page"],
    slots=_read_slots, slow=True, tags=["web"],
    triggers=[r"\b(read|summari[sz]e|scrape|gist of)\b.{0,20}\b(link|page|article|site)\b",
              r"\blink\b.{0,24}\b(say|says|about)\b"],
)
def read_page(url: str = "", topic: str = "", **_) -> Result:
    if not url:
        progress.say(f"Finding a page about “{topic}”…")
        hits = search.search(topic, limit=1) if topic else []
        if not hits:
            return Result.fail("No URL in that.", "Paste a link, or say: search for <topic>")
        url = hits[0].url
    progress.say(f"Fetching {_host(url)}…")
    page = fetch.get(url)
    if not page.text:
        err = fetch.last_error(url)
        return Result.fail(f"Couldn't read {url}.", err or "The page returned nothing.")
    head = f"{page.title}\n{page.url}  ({page.words} words, via {page.via})"

    if llm.enabled():
        progress.say("Reading it…")
    brief = llm.ask(
        f"Page:\n{page.text[:7000]}\n\n"
        + (f"The user asked: {topic}\nAnswer that from the page, then add "
           "up to five bullets of anything else worth knowing.\n" if topic else
           "Say in one sentence what this page is, then up to six bullets of the "
           "specifics: numbers, names, dates, conclusions.\n")
        + "Never copy whole sentences, never describe the layout of the page.",
        system="You read a web page and report what it actually says, briefly.",
        max_tokens=650)
    if not brief:
        why = llm.last_error() or llm.status()["message"]
        return Result(text=f"{head}\n\nI cannot summarise this: {why}\n\n"
                           f"{page.summary(900)}",
                      detail="Add an NVIDIA API key and you get an answer "
                             "instead of the page text.", data=page)
    return Result(text=f"{head}\n\n{brief}", data=page)


_DEEP = re.compile(r"\b(deep|thorough|in.depth|detailed|paper|report|full)\b", re.I)
_SAVE = re.compile(r"\b(?:save|put|write)\s+(?:it|this|that|the (?:report|paper))?\s*"
                   r"(?:to|in|into|as)\s+([\w~:\\/. -]+\.(?:md|txt))", re.I)


def _research_slots(text: str) -> dict:
    save = _SAVE.search(text)
    # The save clause and the "report on" framing are not the topic.
    body = text[:save.start()] if save else text
    body = re.sub(r"\b(and|then)\s*$", "", body.strip(), flags=re.I)
    topic = slots.query_of(body, ("research", "about", "on") + SEARCH_VERBS)
    topic = re.sub(r"^(a\s+|an\s+)?((deep|thorough|detailed|full|in.depth)\s+)?"
                   r"((research|market)\s+)?(report|paper|study|analysis)?\s*(on|about|into|of)\s+",
                   "", topic, flags=re.I).strip()
    return {"topic": topic,
            "sources": slots.count(text, 6),
            "depth": "deep" if _DEEP.search(text) else "quick",
            "save_to": save.group(1).strip() if save else ""}


WRITER = ("You are a research analyst writing for a solo founder or developer who "
          "has to decide something. Be concrete and practical: numbers, names, "
          "prices, dates, trade-offs. Answer from the supplied sources only and "
          "cite every claim with its source number, like [2] or [1][3]. Never "
          "copy sentences from the sources or describe the pages.")


@skill(
    "research",
    "Research a topic across several sites and write up what they say, with "
    "citations; depth='deep' runs two rounds and writes a full report, "
    "save_to writes it as a Markdown file",
    ["research electric cars for me", "do some research on vitamin d",
     "dig into the news about the election", "find out everything about rust lifetimes",
     "compare the best mechanical keyboards",
     "give me the lowdown on creatine from a few sites",
     "what do people say about this drug", "brief me on the housing market",
     "write a research report on", "do deep research into the market for"],
    slots=_research_slots, slow=True, tags=["web"],
    triggers=[r"\bresearch\b", r"\bdig into\b", r"\bbrief me\b", r"\blowdown\b",
              r"\bfind out (everything|more)\b", r"\bcompare\b",
              r"\b(few|several|multiple|couple of) (sites|sources)\b"],
)
def research(topic: str = "", sources: int = 6, depth: str = "quick",
             save_to: str = "", **_) -> Result:
    """Several searches, several pages read at once, one cited write-up.

    depth="deep" is two rounds: after the first read, the fast model names
    what the sources have not answered yet, a second set of searches goes
    after exactly that, and the write-up is a structured report — findings,
    options compared, risks, a recommendation and the open questions — rather
    than a few bullets. save_to writes the report as Markdown (relative to
    the working folder) with its sources listed at the end.
    """
    if not topic:
        return Result.fail("No topic given.", "Try: research <topic>")
    deep = str(depth).lower().startswith("deep")
    wanted = max(3, min(int(sources or (10 if deep else 6)), 14))

    progress.say(f"Planning searches for “{topic}”…")
    pages = _gather(_queries(topic), wanted, set())
    if not pages:
        return Result.fail("Search returned nothing usable.", f"Topic: {topic}")

    if deep:
        progress.say("Looking for what the sources have not answered yet…")
        more = _gather(_gap_queries(topic, pages), max(4, wanted // 2),
                       {p.url for p in pages})
        pages += more

    progress.say(f"Writing it up from {len(pages)} sources…")
    joined = "\n\n".join(f"[{i}] {p.title}\n{p.url}\n{p.text[:3000 if deep else 3500]}"
                          for i, p in enumerate(pages, start=1))
    if deep:
        ask = ("Write a research report in Markdown with these sections: "
               "## Summary (the answer in 3-5 sentences), ## Key findings "
               "(bullets with numbers), ## Options compared (a table when "
               "there are options), ## Risks and caveats, ## Recommendation "
               "(what to do, for a solo founder or developer), ## Open "
               "questions (what the sources do not settle). Cite everything.")
        tokens = 3500
    else:
        ask = ("Open with two or three sentences that actually answer it, then "
               "the specifics as short bullets. Where sources disagree, say so "
               "and cite both. End with one line on what they do not cover.")
        tokens = 2000
    write_up = llm.ask(f"Question: {topic}\n\nSources:\n{joined}\n\n{ask}",
                       system=WRITER, max_tokens=tokens, timeout=240)
    if not write_up:
        write_up = _no_model_note(pages)

    src = "\n".join(f"[{i}] {p.title} — {p.url}" for i, p in enumerate(pages, 1))
    _remember_research(topic, write_up, pages)
    saved = ""
    if save_to:
        saved = _save_report(save_to, topic, write_up, src)
    return Result(text=f"Research: {topic}\n\n{write_up}\n\nSources:\n{src}",
                  detail=f"Saved to {saved}" if saved else "", data=pages)


def _gather(queries: list[str], wanted: int, skip: set) -> list:
    hits, seen = [], set(skip)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for found in pool.map(lambda q: search.search(q, limit=6), queries):
            for hit in found or []:
                if hit.url not in seen:
                    seen.add(hit.url)
                    hits.append(hit)
    if not hits:
        return []
    progress.say(f"Reading {min(len(hits), wanted + 3)} pages…")
    with ThreadPoolExecutor(max_workers=6) as pool:
        fetched = list(pool.map(lambda h: fetch.get(h.url, allow_browser=False),
                                hits[:wanted + 3]))
    return [p for p in fetched if p.words >= 80][:wanted]


def _gap_queries(topic: str, pages) -> list[str]:
    """Searches aimed at what the first round left open."""
    titles = "\n".join(f"- {p.title}: {p.text[:300]}" for p in pages[:8])
    plan = llm.ask_json(
        f"Research topic: {topic}\n\nWhat the first sources cover:\n{titles}\n\n"
        "List 3 web searches for what is still missing for someone deciding "
        "about this: recent numbers, costs or pricing, alternatives, risks, real "
        'user experience. Reply as JSON: {"queries": ["...", "..."]}', timeout=40)
    return [str(q).strip() for q in (plan or {}).get("queries", []) if str(q).strip()][:3]


def _save_report(path: str, topic: str, body: str, sources: str) -> str:
    """Write the report as Markdown in the working folder. Returns the path."""
    import time as _time
    from vb import session
    from vb.library.files import _expand, _unique
    target = _expand(path)
    if not target.is_absolute():
        target = Path(session.cwd()) / target
    if target.suffix.lower() not in (".md", ".txt"):
        target = target.with_suffix(".md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target = _unique(target)
    target.write_text(f"# {topic[:1].upper() + topic[1:]}\n\n"
                      f"*Researched {_time.strftime('%d %B %Y')} by VirtualBuddy.*\n\n"
                      f"{body.strip()}\n\n## Sources\n\n{sources}\n", "utf-8")
    return str(target)


def _queries(topic: str) -> list[str]:
    """Three to four searches that come at the topic from different sides."""
    plan = llm.ask_json(
        f"Topic to research: {topic}\n\nWrite 3 or 4 different web search "
        f"queries that together cover it: the plain question, the most recent "
        f"news or data, and a comparison or criticism angle. Reply as JSON: "
        f'{{"queries": ["...", "..."]}}', timeout=40)
    found = [str(q).strip() for q in (plan or {}).get("queries", []) if str(q).strip()]
    return list(dict.fromkeys([topic, *found]))[:4]


def _remember_research(topic: str, write_up: str, pages) -> None:
    """Keep the gist, so "and what about X?" an hour later has something to
    stand on without searching again."""
    try:
        from vb import memory
        hosts = ", ".join(_host(p.url) for p in pages[:4])
        memory.remember(f"Researched {topic} ({hosts}): "
                        f"{' '.join(write_up.split())[:500]}",
                        kind="research", tags="research web")
    except Exception:
        pass


@skill(
    "extract_links",
    "List every link on a page",
    ["get all the links from this page", "list the links on that site",
     "extract urls from this page", "list the urls on this link",
     "grab every link from that link", "show me all links"],
    slots=lambda t: {"url": slots.first_url(t)}, slow=True, tags=["web"],
)
def extract_links(url: str = "", **_) -> Result:
    if not url:
        return Result.fail("No URL in that.", "Paste a link to pull links from.")
    page = fetch.get(url)
    from vb.web.extract import links as parse_links
    found = parse_links(page.html, base=page.url)
    seen, rows = set(), []
    for href, label in found:
        if href in seen:
            continue
        seen.add(href)
        rows.append(f"- {label or '(no text)'} — {href}")
    if not rows:
        return Result.fail("No links found.", page.url)
    return Result(text=f"{len(rows)} links on {page.title}:\n" + "\n".join(rows[:100]),
                  data=found)
