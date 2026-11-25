"""Where a version's artifact (its extracted text, `FileRecord.artifact_key`) lives: the artifacts bucket, one rule for
every stage and service that writes, reads, copies or deletes one (ADR 70, 71).

The artifacts bucket keeps the extract worker, which opens hostile files, away from the clean bucket that users
download from: its key writes only here. The move from the clean bucket took three releases (expand: both written;
step 2: written here only, the old ones moved; contract: the clean bucket's part gone).
"""
from __future__ import annotations

from typing import Optional

from .config import Settings
from .domain import FileRecord
from .ports import ObjectStore

CONTENT_TYPE = "application/json"


def write(store: ObjectStore, s: Settings, rec: FileRecord, data: bytes) -> None:
    store.put_bytes(s.artifacts_bucket, rec.artifact_key, data, CONTENT_TYPE)


def exists(store: ObjectStore, s: Settings, rec: FileRecord) -> bool:
    return store.head(s.artifacts_bucket, rec.artifact_key) is not None


def read(store: ObjectStore, s: Settings, rec: FileRecord) -> Optional[bytes]:
    """The artifact, or None if there is none."""
    return store.get_bytes(s.artifacts_bucket, rec.artifact_key) if exists(store, s, rec) else None


def copy(store: ObjectStore, s: Settings, src: FileRecord, dst: FileRecord) -> bool:
    """`src`'s artifact copied to `dst`; False if `src` has none."""
    if not exists(store, s, src):
        return False
    store.copy(s.artifacts_bucket, src.artifact_key, s.artifacts_bucket, dst.artifact_key)
    return True


def delete(store: ObjectStore, s: Settings, rec: FileRecord) -> None:
    store.delete(s.artifacts_bucket, rec.artifact_key)
