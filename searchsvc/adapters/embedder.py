"""Embedders. HashingEmbedder needs no model download (dev/tests);
SentenceTransformerEmbedder is the real semantic model (384 dims to match the mapping)."""
from __future__ import annotations

import hashlib
import math
import re
from itertools import pairwise
from typing import Sequence

_TOKEN = re.compile(r"\w+", re.UNICODE)


class HashingEmbedder:
    """Feature hashing of unigrams, bigrams and character trigrams, L2-normalised.

    Deterministic and cheap. Captures lexical/morphological overlap only, not
    meaning, but it exercises the full vector path (index, kNN, fusion).
    """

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

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]


class SentenceTransformerEmbedder:
    def __init__(self, model: str = "sentence-transformers/all-MiniLM-L6-v2", dims: int = 384):
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer(model)
        self.dims = dims

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return self.model.encode(list(texts), batch_size=64, normalize_embeddings=True).tolist()
