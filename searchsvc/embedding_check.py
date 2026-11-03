"""Is the live search index built with the model we embed with? Used by search (vector
search off on a mismatch), the index worker (stops) and readiness."""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from .ports import Embedder, SearchIndex

log = logging.getLogger(__name__)


class EmbeddingCheck:
    """Does the live index hold vectors from the model we embed with? A query vector from
    one model compared with chunk vectors from another ranks noise, and an index worker
    would write a mix. Re-read every `ttl_s`: `reindex --swap` changes it without a restart."""

    def __init__(self, index: SearchIndex, embedder: Embedder, ttl_s: float = 60,
                 clock: Callable[[], float] = time.monotonic):
        self.index = index
        self.embedder = embedder
        self.ttl_s = ttl_s
        self.clock = clock
        self._next = 0.0
        self._problem: Optional[str] = None

    def mismatch(self) -> Optional[str]:
        """None when they match (or the index can't be asked right now: keep the last answer)."""
        if self.clock() >= self._next:
            self._next = self.clock() + self.ttl_s
            try:
                live = self.index.embedding_model()
            except Exception:  # noqa: BLE001 - an index outage shows up in the search itself
                return self._problem
            problem = None if live == self.embedder.model else (
                f"the search index holds {live} vectors, but the embedder is {self.embedder.model}: "
                "vector search is off until `python -m searchsvc reindex --into <new> --swap`")
            if problem != self._problem:
                (log.error if problem else log.info)(problem or "search index and embedder match again")
            self._problem = problem
        return self._problem
