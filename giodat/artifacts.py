"""Where a version's artifact (its extracted text, `FileRecord.artifact_key`) lives: one rule for every stage and
service that writes, reads, copies or deletes one (ADR 70).

The artifacts bucket keeps the extract worker, which opens hostile files, away from the clean bucket that users
download from. The move goes in three releases, as every contract between deployables does (CLAUDE.md, "Contracts
change compatibly"):
1. this one (expand): written to both buckets (the previous release reads the clean one during a rollout); read
   from the artifacts bucket first, then the clean one (written by the previous release); deleted from both;
2. next: written to the artifacts bucket only; the extract worker loses its write to the clean bucket, and a
   backfill moves the old artifacts (STATUS);
3. then (contract): the clean bucket's reads and deletes go.
"""
from __future__ import annotations

from typing import Optional

from .config import Settings
from .domain import FileRecord
from .ports import ObjectStore

CONTENT_TYPE = "application/json"


def _buckets(s: Settings) -> tuple[str, str]:
    return s.artifacts_bucket, s.clean_bucket   # the artifacts bucket first


def write(store: ObjectStore, s: Settings, rec: FileRecord, data: bytes) -> None:
    for bucket in _buckets(s):
        store.put_bytes(bucket, rec.artifact_key, data, CONTENT_TYPE)


def where(store: ObjectStore, s: Settings, rec: FileRecord) -> Optional[str]:
    """The bucket holding the artifact, or None if neither does."""
    return next((b for b in _buckets(s) if store.head(b, rec.artifact_key) is not None), None)


def read(store: ObjectStore, s: Settings, rec: FileRecord) -> Optional[bytes]:
    bucket = where(store, s, rec)
    return None if bucket is None else store.get_bytes(bucket, rec.artifact_key)


def copy(store: ObjectStore, s: Settings, src: FileRecord, dst: FileRecord) -> bool:
    """`src`'s artifact copied to `dst` in both buckets; False if `src` has none."""
    bucket = where(store, s, src)
    if bucket is None:
        return False
    for target in _buckets(s):
        store.copy(bucket, src.artifact_key, target, dst.artifact_key)
    return True


def delete(store: ObjectStore, s: Settings, rec: FileRecord) -> None:
    for bucket in _buckets(s):
        store.delete(bucket, rec.artifact_key)
