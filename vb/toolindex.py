"""Tool search: which few of all the tools this request should be shown.

The same idea as OpenAI's `tool_search`. Every tool is *deferred*: none of
them goes into the prompt by default. A cheap search scores them all against
the request, the best few are offered, and the model can call `search_tools`
mid-task to load more. With fifty tools today and the block library adding
more, sending every schema on every turn would cost three times the tokens
and — measured on small models before — make the choice worse, not better.

Two scores, because each fails where the other works:

* **n-grams** (`vb/textvec.py`, the router's own vectors, plus its trigger
  bonuses) are exact about wording. "disk space" finds `disk_hogs`.
* **embeddings** (NVIDIA's model, cached on disk per tool) are about meaning.
  "organise my downloads by type" found `move_file` first, which no word in
  the request names; the n-gram menu for that request did not include it.

Embedding cosines here sit around 0.1–0.4 where n-gram scores run to 1.0, so
the embedding score is rescaled before the two are blended.
"""
from __future__ import annotations

import hashlib
import json
import threading

import numpy as np

from vb import config, embed, textvec

EMBED_WEIGHT = 0.35        # measured: higher weights lost top-1 hits
EMBED_SCALE = 2.5          # puts embedding cosines on the n-gram scale
_lock = threading.Lock()
_index: "Index | None" = None


def _text(tool) -> str:
    phrases = []
    try:
        from vb.registry import get
        skill = get(tool.name)
        phrases = list(skill.phrases) if skill else []
    except Exception:
        pass
    words = tool.name.replace("_", " ")
    return " . ".join([words, tool.description.strip(), *phrases[:8]])


class Index:
    def __init__(self, tools: dict):
        self.names = list(tools)
        self.texts = [_text(t) for t in tools.values()]
        self.ngram = textvec.encode([t.lower() for t in self.texts])
        self.vectors = self._embeddings()

    # ---------------------------------------------------------- embeddings
    def _embeddings(self) -> np.ndarray | None:
        """One vector per tool, cached by a hash of its text, so a tool is
        embedded once per change, not once per launch."""
        path = config.data_dir() / "tool_vectors.json"
        try:
            cache = json.loads(path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            cache = {}
        model = embed.model() or ""
        keys = [hashlib.sha1(f"{model}|{t}".encode()).hexdigest()
                for t in self.texts]
        missing = [i for i, k in enumerate(keys) if k not in cache]
        if missing and model:
            got = embed.embed([self.texts[i] for i in missing], input_type="passage")
            if got:
                for i, vec in zip(missing, got):
                    cache[keys[i]] = vec
                try:
                    path.write_text(json.dumps(cache), "utf-8")
                except OSError:
                    pass
        if not all(k in cache for k in keys):
            return None
        m = np.asarray([cache[k] for k in keys], dtype=np.float32)
        return m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-9)

    # --------------------------------------------------------------- search
    def scores(self, query: str, use_embeddings: bool = True) -> dict[str, float]:
        lexical = textvec.similarity(self.ngram, textvec.encode(query.lower())[0])
        out = {n: float(s) for n, s in zip(self.names, lexical)}
        # The router's view too: best phrase plus trigger bonuses. It knows
        # things the flat text does not, such as `requires` words.
        try:
            from vb import tools
            for match in tools._router().rank(query, top=8, slots=False):
                if match.skill.name in out:
                    out[match.skill.name] = max(out[match.skill.name], match.score)
        except Exception:
            pass
        if use_embeddings and self.vectors is not None:
            q = embed.embed_query(query)
            if q:
                qv = np.asarray(q, dtype=np.float32)
                qv /= np.linalg.norm(qv) + 1e-9
                semantic = self.vectors @ qv
                for n, s in zip(self.names, semantic):
                    out[n] = ((1 - EMBED_WEIGHT) * out[n]
                              + EMBED_WEIGHT * min(1.0, float(s) * EMBED_SCALE))
        return out

    def search(self, query: str, k: int = 5, exclude=(),
               use_embeddings: bool = True) -> list[tuple[str, float]]:
        ranked = sorted(self.scores(query, use_embeddings).items(),
                        key=lambda kv: kv[1], reverse=True)
        return [(n, s) for n, s in ranked if n not in exclude][:k]


def index(refresh: bool = False) -> Index:
    """The index over every non-primitive tool. Rebuilt when the tool set
    changes (a server restarts, a block is saved)."""
    global _index
    from vb import tools
    with _lock:
        searchable = {n: t for n, t in tools.all_tools().items()
                      if n not in tools.PRIMITIVE_NAMES}
        if refresh or _index is None or _index.names != list(searchable):
            _index = Index(searchable)
        return _index
