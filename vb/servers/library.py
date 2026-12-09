"""The block library as tools: every block and saved recipe, one tool each.

Blocks are plain functions, so this module builds the skills for them rather
than declaring each with `@skill`: name and docstring from the function, the
argument schema from its signature, phrases from the library's metadata, and
`danger` from the same sandbox classifier that guards `run_python` — a block
that deletes or moves things asks first, without anyone having to remember to
mark it.

A raw request ("hash every jpg on my desktop") reaches a block as `_prompt`,
and the fast model reads the arguments out of it against the signature. Blocks
have no hand-written slot parser, and writing one per block would defeat the
point of blocks being cheap to add.
"""
from __future__ import annotations

import inspect
import json

from vb import library, sandbox
from vb.registry import Result, Skill, all_skills


def _render(value) -> str:
    """A block's plain data as text for the model or the panel."""
    if value is None:
        return "Done."
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(
            isinstance(g, list) and all(isinstance(v, str) for v in g) for g in value):
        return f"{len(value)} groups:\n" + "\n".join(
            f"  {i}. " + "\n     ".join(group) for i, group in enumerate(value, 1))
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return f"{len(value)} items:\n" + "\n".join(f"  {v}" for v in value[:200]) + \
            (f"\n… and {len(value) - 200} more" if len(value) > 200 else "")
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        # Rows: one line each, fields as "key: value".
        return f"{len(value)} found:\n" + "\n".join(
            "  " + "  ·  ".join(f"{k}: {_short(v)}" for k, v in row.items())
            for row in value[:100])
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, list):
                lines.append(f"{k} ({len(v)}):" + "".join(f"\n    {_short(x, 140)}" for x in v[:30]))
            elif isinstance(v, dict):
                lines.append(f"{k}: " + ", ".join(f"{a} {_short(b)}" for a, b in v.items()))
            else:
                lines.append(f"{k}: {_short(v, 200)}")
        return "\n".join(lines)
    if isinstance(value, bool):
        return "Yes." if value else "No."
    return str(value)[:8000]


def _short(value, width: int = 80) -> str:
    text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    return text if len(text) <= width else text[:width - 1] + "…"


def _args(fn, prompt: str) -> dict:
    """Read by name and type first (free); the model only when that leaves a
    required argument empty."""
    from vb import nlp
    args, complete = nlp.quick_args(fn, prompt)
    if complete:
        return args
    return {**args, **fill_args(fn, prompt)}


def fill_args(fn, prompt: str) -> dict:
    """The function's arguments, read out of a request by the fast model."""
    from vb import backends
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    if not sig.parameters:
        return {}
    raw = backends.ask_text(
        f"Request: {prompt}\n\nFunction: {library.signature(fn)}\n"
        f"{inspect.getdoc(fn) or ''}\n\nReply with only a JSON object of the "
        f"argument values the request gives. Use full Windows paths, or the "
        f"plain folder name (downloads, desktop, documents) when that is what "
        f"was said. Leave out arguments the request does not mention.",
        system="You extract function arguments. Reply with JSON only.",
        tier="fast", timeout=40, max_tokens=300) or ""
    start, end = raw.find("{"), raw.rfind("}")
    try:
        args = json.loads(raw[start:end + 1]) if start >= 0 else {}
    except json.JSONDecodeError:
        args = {}
    return {k: v for k, v in args.items() if k in sig.parameters}


def _skill(name: str, fn) -> Skill:
    try:
        source = inspect.getsource(fn)
    except (OSError, TypeError):
        source = ""
    verdict = sandbox.classify(source, python=True)
    kind = library.kind(name)
    shipped = library.shipped_danger(name)
    danger = shipped if shipped is not None else (
        verdict.action == "confirm" or (
            kind == "recipe" and any(f"{d}(" in source for d in _dangerous())))
    doc = (inspect.getdoc(fn) or name.replace("_", " ")).strip()

    def run(**args):
        try:
            value = fn(**args)
        except TypeError as exc:
            return Result.fail(f"{name} needs different arguments.",
                               f"{exc}. Signature: {library.signature(fn)}")
        except Exception as exc:
            return Result.fail(f"{name} failed.", f"{type(exc).__name__}: {exc}")
        return Result(text=_render(value))

    meta = library.read_meta().get(name) or {}
    return Skill(
        name=name, description=doc.splitlines()[0][:300],
        phrases=library.phrases(name), run=run,
        triggers=library.triggers(name),
        slots=lambda text: _args(fn, text),
        danger=danger, slow=True,
        tags=["library", kind] + (["learned"] if kind == "recipe" else []),
        schema=None if not meta.get("schema") else meta["schema"])


_danger_cache: set[str] | None = None


def _dangerous() -> set[str]:
    """Blocks whose own code moves or deletes things."""
    global _danger_cache
    if _danger_cache is None:
        _danger_cache = set()
        for name, fn in library.load().items():
            shipped = library.shipped_danger(name)
            if shipped is not None:
                if shipped:
                    _danger_cache.add(name)
                continue
            try:
                if sandbox.classify(inspect.getsource(fn), python=True).action != "allow":
                    _danger_cache.add(name)
            except (OSError, TypeError):
                continue
    return _danger_cache


def _register() -> None:
    registry = all_skills()
    for name, fn in library.load(refresh=True).items():
        registry.setdefault(name, _skill(name, fn))
    # Keep run's signature visible to the schema builder.
    for name, fn in library.load().items():
        if name in registry:
            registry[name].run.__signature__ = inspect.signature(fn)
            registry[name].run.__wrapped_fn__ = fn


_register()
