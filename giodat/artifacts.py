"""Where a version's artifact (its extracted text, `FileRecord.artifact_key`) lives: one rule for every stage and
service that writes, reads, copies or deletes one (ADR 70).

The artifacts bucket keeps the extract worker, which opens hostile files, away from the clean bucket that users
download from. The move goes in three releases, as every contract between deployables does (CLAUDE.md, "Contracts
change compatibly"):
1. (expand, released 2026-11-24): written to both buckets (the release before read the clean one during a rollout);
   read from the artifacts bucket first, then the clean one; deleted from both;
2. this one: written to the artifacts bucket only, and the extract worker no longer writes or deletes in the clean
   bucket; `move_old` (`admin move-artifacts`, once this is out everywhere) moves the old artifacts over;
3. then (contract): the extract key's write to the clean bucket goes (no running code needs it any more), the clean
   bucket's reads and deletes, `move_old` and its identity.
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
    store.put_bytes(s.artifacts_bucket, rec.artifact_key, data, CONTENT_TYPE)


def discard(store: ObjectStore, s: Settings, rec: FileRecord) -> None:
    """Undo `write` (the extract stage's cleanup: from step 3 its key may not delete in the clean bucket)."""
    store.delete(s.artifacts_bucket, rec.artifact_key)


def where(store: ObjectStore, s: Settings, rec: FileRecord) -> Optional[str]:
    """The bucket holding the artifact, or None if neither does."""
    return next((b for b in _buckets(s) if store.head(b, rec.artifact_key) is not None), None)


def read(store: ObjectStore, s: Settings, rec: FileRecord) -> Optional[bytes]:
    bucket = where(store, s, rec)
    return None if bucket is None else store.get_bytes(bucket, rec.artifact_key)


def copy(store: ObjectStore, s: Settings, src: FileRecord, dst: FileRecord) -> bool:
    """`src`'s artifact, wherever it is, copied to `dst` in the artifacts bucket; False if `src` has none."""
    bucket = where(store, s, src)
    if bucket is None:
        return False
    store.copy(bucket, src.artifact_key, s.artifacts_bucket, dst.artifact_key)
    return True


def delete(store: ObjectStore, s: Settings, rec: FileRecord) -> None:
    for bucket in _buckets(s):
        store.delete(bucket, rec.artifact_key)


def move_old(store: ObjectStore, s: Settings, apply: bool) -> dict:
    """Every artifact still in the clean bucket into the artifacts bucket (copied where that lacks it), then out of
    the clean one. Run once step 2 is out everywhere (before, step-1 pods still write clean copies). Idempotent. A
    version ended while this runs either loses its artifact first (`gone`: skipped) or after the copy (its copy left
    in the artifacts bucket, which the orphan sweep finds). `apply=False` counts."""
    moved = copies_removed = gone = 0
    # shortcut: lists the whole clean bucket (the files too) to find the artifacts; a one-off, fine for millions
    for obj in store.list_objects(s.clean_bucket):
        key = obj["key"]
        if not key.startswith("artifacts/"):
            continue
        if store.head(s.artifacts_bucket, key) is not None:
            copies_removed += 1
        else:
            if apply:
                try:
                    store.copy(s.clean_bucket, key, s.artifacts_bucket, key)
                except Exception:
                    if store.head(s.clean_bucket, key) is not None:
                        raise   # not deleted meanwhile: a real failure
                    gone += 1
                    continue
            moved += 1
        if apply:
            store.delete(s.clean_bucket, key)
    return {"moved": moved, "copies_removed": copies_removed, "gone": gone, "apply": apply}
