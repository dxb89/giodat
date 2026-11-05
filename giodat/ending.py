"""Ending a version (GLOSSARY "End"): rejected, failed, expired, deleted or pruned.

A dead version's bytes don't outlive it (invariant 6), so every ending carries its cleanup in
its own transaction: a deletion message the deleter acts on, never a storage call left to run
afterwards (a crash in between would keep the bytes forever, outside the quota). The one
exception is content refused after verification (the scan's verdict): it moves to the quarantine
for inspection, which expires it. Callers keep their own metrics, audit records and logs.
"""
from __future__ import annotations

from typing import Iterable, Optional, Sequence

from .config import Settings
from .domain import DEAD, FileRecord, FileStatus, ReasonCode
from .messages import deletion_message
from .ports import FileRepo, ObjectStore

_UNVERIFIED = frozenset({FileStatus.PENDING})


def end_version(repo: FileRepo, settings: Settings, rec: FileRecord, from_statuses: Iterable[FileStatus],
                outcome: FileStatus, *, reason: str, reason_code: str, now: float,
                store: Optional[ObjectStore] = None) -> bool:
    """End one version if it's still in `from_statuses`; False if it moved on meanwhile (nothing
    happened then). Pruning and deleting one version are both `DELETED`. `store` is needed only to
    reject verified content (it moves to the quarantine)."""
    if outcome not in DEAD:
        raise ValueError(f"{outcome.value} is not an ending")
    leaving = frozenset(from_statuses)
    outbox = [deletion_message(settings.topics.deleted, rec.file_id, [rec], scope="version")]
    if outcome == FileStatus.REJECTED and not leaving <= _UNVERIFIED:
        if leaving & _UNVERIFIED:
            raise ValueError("a rejection leaves either unverified or verified statuses, not both")
        if store is None:
            raise ValueError("rejecting verified content moves it to the quarantine: pass the store")
        # kept for inspection. Storage can't join the transaction, so move first: a crash before the
        # transition leaves the version where it was (retried), its bytes in the quarantine (expired)
        key = rec.object_key
        store.copy(settings.untrusted_bucket, key, settings.quarantine_bucket, key)
        store.delete(settings.untrusted_bucket, key)
        outbox = []
    return repo.transition(rec.file_id, leaving, outcome, outbox=outbox, version=rec.version,
                           reason=reason, reason_code=reason_code, updated_at=now)


def end_file(repo: FileRepo, settings: Settings, file_id: str, versions: Sequence[FileRecord], *,
             reason: str, reason_code: str = ReasonCode.DELETED) -> bool:
    """End a whole file (a user's delete, a purge): every live version, with all their bytes.
    False if it was already deleted."""
    msg = deletion_message(settings.topics.deleted, file_id, versions, scope="file")
    return repo.delete_file(file_id, outbox=[msg], reason=reason, reason_code=reason_code)
