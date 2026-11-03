"""Embedders. HashingEmbedder needs no model (tests, dev without the service); HttpEmbedder
calls an embedding service (Hugging Face text-embeddings-inference: `embeddings` in compose)."""
from __future__ import annotations

import hashlib
import math
import re
from itertools import pairwise
from typing import Any, Sequence

_TOKEN = re.compile(r"\w+", re.UNICODE)


class HashingEmbedder:
    """Feature hashing of unigrams, bigrams and character trigrams, L2-normalised.

    Deterministic and cheap. Captures lexical/morphological overlap only, not
    meaning, but it exercises the full vector path (index, kNN, fusion).
    """

    model = "hashing"

    def __init__(self, dims: int = 384):
        self.dims = dims

    def _features(self, text: str) -> list[str]:
        toks = [t.lower() for t in _TOKEN.findall(text)]
        feats = list(toks)
        feats += [f"{a}_{b}" for a, b in pairwise(toks)]
        for t in toks:
            padded = f"#{t}#"
            feats += [f"c:{padded[i:i + 3]}" for i in range(len(padded) - 2)]
        return feats

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        counts: dict[str, int] = {}
        for f in self._features(text):
            counts[f] = counts.get(f, 0) + 1
        for f, c in counts.items():
            h = hashlib.blake2b(f.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % self.dims
            sign = 1.0 if h[4] & 1 else -1.0
            vec[idx] += sign * (1.0 + math.log(c))
        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0.0:
            vec[0] = 1.0  # Elasticsearch rejects zero-magnitude vectors for cosine
            return vec
        return [x / norm for x in vec]

    def embed(self, texts: Sequence[str], kind: str = "document") -> list[list[float]]:
        return [self._embed_one(t) for t in texts]


class HttpEmbedder:
    """text-embeddings-inference's POST /embed. Prefixes for asymmetric models (e5:
    "query: " / "passage: "). Over-long input is truncated to the model's limit (512
    tokens for e5-small), not rejected."""

    # The server runs one batch at a time on CPU: a query that arrives meanwhile waits for it.
    # Measured (6 cores, ~400-token chunks): 32 chunks take 5.5 s, so a query waited ~5.3 s;
    # with 8 (1.1 s per batch) it waits ~1 s. (The server accepts up to 32 per request.)
    BATCH = 8

    def __init__(self, url: str, model: str, dims: int, query_prefix: str = "", document_prefix: str = "",
                 timeout: float = 60, query_timeout: float = 2, session: Any = None):
        if session is None:
            import requests
            session = requests.Session()
        self.url = url.rstrip("/")
        self.model = model
        self.dims = dims
        self.prefix = {"query": query_prefix, "document": document_prefix}
        # a user waits on a query (then search answers keyword-only); a worker on documents
        self.timeouts = {"query": query_timeout, "document": timeout}
        self.http = session

    def embed(self, texts: Sequence[str], kind: str = "document") -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            inputs = [self.prefix[kind] + t for t in texts[i:i + self.BATCH]]
            resp = self.http.post(f"{self.url}/embed", json={"inputs": inputs, "normalize": True, "truncate": True},
                                  timeout=self.timeouts[kind])
            resp.raise_for_status()
            vectors = resp.json()
            if len(vectors) != len(inputs) or any(len(v) != self.dims for v in vectors):
                raise RuntimeError(f"embedding service returned {len(vectors)} vectors of "
                                   f"{len(vectors[0]) if vectors else 0} dims; expected {len(inputs)} of {self.dims}")
            out += vectors
        return out

    def ping(self, timeout: float) -> None:
        """Readiness: the service answers, and runs the model we record in the index (it
        loads whatever its own --model-id says; a same-sized other model would mix silently)."""
        resp = self.http.get(f"{self.url}/info", timeout=timeout)
        resp.raise_for_status()
        if (served := resp.json().get("model_id")) != self.model:
            raise RuntimeError(f"embedding service runs {served}, EMBEDDING_MODEL says {self.model}")
