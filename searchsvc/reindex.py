"""Rebuild the search index from the source of truth (design review #3).

Elasticsearch only holds what Postgres (which version of which file is current,
its ACL) and the artifacts (`artifacts/<key>/chunks.json`) already say, so it can
be rebuilt from them: for a new embedding model (vectors can't be mixed), tenant
routing, a mapping fix, or a lost cluster. `python -m searchsvc reindex --into N`.

Procedure (README "Rebuilding the search index"): stop the index-writing workers,
rebuild into a new index, check the count, move the alias, start the workers.
Their queued messages are idempotent and read the current state from Postgres.
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from .config import Settings
from .pipeline import chunk_documents
from .ports import Embedder, FileRepo, IndexAdmin, ObjectStore, SearchIndex

log = logging.getLogger(__name__)


def index_body(template: dict, model: str, dims: int, shards: Optional[int] = None, routed: bool = False) -> dict:
    """`es/chunks-index.json` adjusted for this rebuild: the embedder (model, recorded in `_meta`
    so the API and index worker can tell when it no longer matches, and its dimensions), the
    shard count, and required routing (a routed write can't land on the wrong shard)."""
    body = copy.deepcopy(template)
    body["mappings"]["properties"]["embedding"]["dims"] = dims
    body["mappings"]["_meta"] = {**body["mappings"].get("_meta", {}), "embedding_model": model, "embedding_dims": dims}
    if shards:
        body.setdefault("settings", {})["number_of_shards"] = shards
    if routed:
        body["mappings"]["_routing"] = {"required": True}
    return body


@dataclass
class ReindexResult:
    files: int = 0
    chunks: int = 0
    missing_artifacts: list[str] = field(default_factory=list)  # file ids: their text is gone


class Reindexer:
    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore, embedder: Embedder,
                 target: SearchIndex, page: int = 200):
        self.s = settings
        self.repo = repo
        self.store = store
        self.embedder = embedder
        self.target = target
        self.page = page

    def run(self, progress: Optional[Callable[[ReindexResult], None]] = None) -> ReindexResult:
        """Every live file's current version into `target`. Safe to re-run (same `_id`s)."""
        out = ReindexResult()
        after: Optional[str] = None
        while recs := self.repo.list_indexed(after, self.page):
            for rec in recs:
                if self.store.head(self.s.clean_bucket, rec.artifact_key) is None:
                    log.warning("file %s v%s: artifact missing, not indexed", rec.file_id, rec.version)
                    out.missing_artifacts.append(rec.file_id)
                    continue
                artifact = json.loads(self.store.get_bytes(self.s.clean_bucket, rec.artifact_key))
                docs = chunk_documents(rec, artifact["chunks"], self.embedder)
                self.target.bulk_index(docs)
                out.files += 1
                out.chunks += len(docs)
            after = recs[-1].file_id
            if progress:
                progress(out)
        return out


class ReindexError(Exception):
    pass


def rebuild(admin: IndexAdmin, reindexer: Reindexer, into: str, body: dict, swap: bool,
            progress: Optional[Callable[[ReindexResult], None]] = None) -> dict:
    """Create `into` (or continue into it), fill it, check it, and with `swap` move the alias."""
    live = admin.alias_indices()
    if into in live:
        raise ReindexError(f"{into} is the live index; rebuild into a new one")
    created = admin.create_index(into, body)
    result = reindexer.run(progress)
    count = admin.count(into)
    report = {"index": into, "created": created, "live_before": live, "files": result.files,
              "chunks": result.chunks, "count": count, "missing_artifacts": result.missing_artifacts}
    # more is possible (a re-run into an index with since-deleted files); fewer means writes were lost
    if count < result.chunks:
        raise ReindexError(f"{into} holds {count} chunks, expected {result.chunks}; not switching")
    if count > result.chunks and swap:
        raise ReindexError(f"{into} holds {count} chunks, more than the {result.chunks} written: it has "
                           "leftovers from an earlier run (deleted files); delete it and rebuild")
    if swap:
        report["left"] = admin.move_alias(into)
    return report
