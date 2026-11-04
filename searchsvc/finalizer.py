"""Completion trust boundary: storage events -> verified 'uploaded' + outbox.

Also holds the reconciler (backstop for lost events) and the outbox relay.
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import TYPE_CHECKING, Callable, Optional
from urllib.parse import unquote_plus

from . import metrics
from .config import Settings
from .domain import FileRecord, FileStatus, ReasonCode, ValidationError, parse_object_key
from .messages import deletion_message, stage_message, uploaded_message
from .ports import FileRepo, ObjectInfo, ObjectStore, OutboxMessage, Publisher, Repo

if TYPE_CHECKING:  # for annotations only
    from .usage import UsageService

log = logging.getLogger(__name__)


class Finalizer:
    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.repo = repo
        self.store = store
        self.clock = clock

    # ------------------------------------------------------------ event entry
    def handle_message(self, message: dict) -> list[str]:
        """Consumer entry point for the s3-events topic, which carries both
        storage notifications ({"Records": [...]}) and explicit finalize
        requests from the API's complete call ({"finalize": file_id})."""
        if "finalize" in message:
            self.finalize(message["finalize"], message.get("version"))
            return [message["finalize"]]
        return self.handle_s3_event(message)

    def handle_s3_event(self, event: dict) -> list[str]:
        """Handle an S3-shaped event ({"Records": [...]}). Returns handled file ids."""
        handled = []
        for record in event.get("Records", []):
            name = record.get("eventName", "")
            if not name.startswith("ObjectCreated"):
                continue
            s3 = record.get("s3", {})
            if s3.get("bucket", {}).get("name") != self.s.untrusted_bucket:
                continue
            key = unquote_plus(s3.get("object", {}).get("key", ""))  # S3 URL-encodes keys
            try:
                _, file_id, version = parse_object_key(key)
            except ValidationError:
                log.warning("ignoring foreign key %r", key)
                continue
            self.finalize(file_id, version)
            handled.append(file_id)
        return handled

    # ------------------------------------------------------------ core
    def finalize(self, file_id: str, version: Optional[int] = None) -> Optional[FileRecord]:
        """Idempotent. Safe to call from events, the API and the reconciler."""
        rec = self.repo.get(file_id, version)
        if rec is None or rec.deleted:
            return rec  # orphan object: lifecycle rule / sweeper deletes it
        if rec.status != FileStatus.PENDING:
            return rec  # duplicate event or already finalised

        bucket, key = self.s.untrusted_bucket, rec.object_key
        if rec.expires_at and rec.expires_at < self.clock():
            self._expire(rec)
            return self.repo.get(file_id, rec.version)

        info = self.store.head(bucket, key)
        if info is None:
            return rec  # not uploaded yet (or event raced ahead of storage)

        if info.size != rec.size:
            return self._reject(rec, f"size mismatch: expected {rec.size}, got {info.size}", ReasonCode.SIZE_MISMATCH)

        if self._sha256(bucket, key, info) != rec.sha256:
            return self._reject(rec, "checksum mismatch", ReasonCode.CHECKSUM_MISMATCH)

        msg = uploaded_message(self.s.topics.uploaded, rec)
        # conditional update + outbox insert in ONE transaction: exactly one winner
        self.repo.transition(file_id, [FileStatus.PENDING], FileStatus.UPLOADED,
                             outbox=[msg], version=rec.version, updated_at=self.clock())
        return self.repo.get(file_id, rec.version)

    def _sha256(self, bucket: str, key: str, info: ObjectInfo) -> str:
        # fast path: the store already verified a full-object checksum (one HEAD)
        if info.sha256:
            return info.sha256
        # fallback (e.g. SeaweedFS): stream and hash. Runs in the finalizer
        # worker, never in an API request.
        digest = hashlib.sha256()
        for part in self.store.iter_bytes(bucket, key):
            digest.update(part)
        return digest.hexdigest()

    def _reject(self, rec: FileRecord, reason: str, code: str) -> Optional[FileRecord]:
        metrics.UPLOAD_REJECTED.inc(reason=code)
        # the cleanup rides the transition: a crash right after it can't leave the bytes behind
        purge = deletion_message(self.s.topics.deleted, rec.file_id, [rec], scope="version")
        self.repo.transition(rec.file_id, [FileStatus.PENDING], FileStatus.REJECTED, outbox=[purge],
                             version=rec.version, reason=reason, reason_code=code, updated_at=self.clock())
        return self.repo.get(rec.file_id, rec.version)

    def _expire(self, rec: FileRecord) -> None:
        # the deleter aborts the multipart upload (the message carries its id) and removes any bytes
        purge = deletion_message(self.s.topics.deleted, rec.file_id, [rec], scope="version")
        self.repo.transition(rec.file_id, [FileStatus.PENDING], FileStatus.EXPIRED, outbox=[purge],
                             version=rec.version, reason="upload not completed in time",
                             reason_code=ReasonCode.EXPIRED, updated_at=self.clock())


class Reconciler:
    """Backstop for everything that can get stuck:

    - PENDING past reconcile_after_s: lost storage event -> finalize (or expire).
    - UPLOADED / SCANNED / EXTRACTED past stuck_after_s: the stage message was
      lost or dead-lettered -> re-publish it, up to max_stage_attempts times,
      then mark the file FAILED so the user isn't left waiting forever.
      Unless the stage is still getting through its queue (some file moved on within
      stuck_after_s): then the file is waiting in a backlog, not lost. Re-publish it
      anyway (in case it was lost; behind the original it's a no-op) but don't count
      it, so a long backlog (a folder drop, CPU-bound embedding) never fails files.
      A message the stage dead-lettered does count (`count_dead_letter`): a file
      that fails every time ends failed even while other files flow.
    """

    def __init__(self, settings: Settings, repo: FileRepo, finalizer: Finalizer,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.repo = repo
        self.finalizer = finalizer
        self.clock = clock

    def count_dead_letter(self, status: FileStatus, payload: dict) -> None:
        """A stage gave up on this file's message (DLQ): one failed attempt. Files only
        waiting in a backlog never get here, so they're never failed for it."""
        rec = self.repo.get(payload["file_id"], payload.get("version"))
        if rec is not None and not rec.deleted and rec.status == status:
            self.repo.transition(rec.file_id, [status], status, version=rec.version, attempts=rec.attempts + 1)

    def _stage_topics(self) -> dict[FileStatus, str]:
        t = self.s.topics
        return {FileStatus.UPLOADED: t.uploaded, FileStatus.SCANNED: t.scanned,
                FileStatus.EXTRACTED: t.extracted}

    def run_once(self, limit: int = 500) -> dict[str, int]:
        counts = {"checked": 0, "finalized": 0, "expired": 0, "rejected": 0,
                  "stuck": 0, "backlog": 0, "requeued": 0, "failed": 0}
        now = self.clock()
        for rec in self.repo.list_stale(FileStatus.PENDING, now - self.s.reconcile_after_s, limit):
            counts["checked"] += 1
            after = self.finalizer.finalize(rec.file_id, rec.version)
            if after is None:
                continue
            if after.status == FileStatus.UPLOADED:
                counts["finalized"] += 1
            elif after.status == FileStatus.EXPIRED:
                counts["expired"] += 1
            elif after.status == FileStatus.REJECTED:
                counts["rejected"] += 1

        for status, topic in self._stage_topics().items():
            stale = self.repo.list_stale(status, now - self.s.stuck_after_s, limit)
            busy = bool(stale) and self.repo.progressed_past(status, now - self.s.stuck_after_s)
            for rec in stale:
                counts["stuck"] += 1
                if rec.attempts >= self.s.max_stage_attempts:
                    # its bytes go with it: dead versions don't count against the quota
                    purge = deletion_message(self.s.topics.deleted, rec.file_id, [rec], scope="version")
                    if self.repo.transition(rec.file_id, [status], FileStatus.FAILED, outbox=[purge],
                                            version=rec.version,
                                            updated_at=now, reason_code=ReasonCode.STUCK,
                                            reason=f"stuck in {status.value} after {rec.attempts} retries"):
                        counts["failed"] += 1
                    continue
                if busy:
                    counts["backlog"] += 1
                msg = uploaded_message(topic, rec) if status == FileStatus.UPLOADED else \
                    stage_message(topic, rec.file_id, rec.version)
                # same-status transition: bumps attempts (not in a backlog) + updated_at, only if still stuck
                if self.repo.transition(rec.file_id, [status], status, outbox=[msg], version=rec.version,
                                        attempts=rec.attempts + (0 if busy else 1), updated_at=now):
                    counts["requeued"] += 1
        for action in ("finalized", "expired", "rejected", "requeued", "backlog", "failed"):
            if counts[action]:
                metrics.RECONCILER_ACTIONS.inc(counts[action], action=action)
        return counts


class OutboxRelay:
    """Publishes committed outbox rows. At-least-once: consumers are idempotent.
    Safe to run several instances: rows are claimed with SKIP LOCKED."""

    def __init__(self, repo: FileRepo, publisher: Publisher):
        self.repo = repo
        self.publisher = publisher

    def _send(self, msgs: list[OutboxMessage]) -> None:
        for m in msgs:
            self.publisher.publish(m.topic, m.key, m.payload)
        self.publisher.flush()  # rows are marked sent only after the broker acked

    def run_once(self, limit: int = 100) -> int:
        n = self.repo.relay_outbox(limit, self._send)
        if n:
            metrics.OUTBOX_PUBLISHED.inc(n)
        metrics.OUTBOX_OLDEST_AGE.set(self.repo.outbox_oldest_unsent_age())
        return n


class Housekeeper:
    """Periodic jobs: outbox/idempotency/audit cleanup, version retention,
    daily usage rollups."""

    def __init__(self, settings: Settings, repo: Repo, clock: Callable[[], float] = time.time,
                 usage: Optional[UsageService] = None, store: Optional[ObjectStore] = None):
        self.s = settings
        self.repo = repo
        self.clock = clock
        self.usage = usage
        self.store = store

    def run_once(self) -> dict[str, int]:
        """Each job on its own: one failing (a timeout, storage down) must not skip the rest,
        or e.g. a stuck audit purge would stop usage rollups for good. Failed jobs are left out."""
        now = self.clock()
        jobs: dict[str, Callable[[], int]] = {
            "outbox_purged": lambda: self.repo.purge_outbox(now - self.s.outbox_retention_s),
            "idempotency_expired": lambda: self.repo.expire_idempotency_keys(now - self.s.idempotency_ttl_s),
            "versions_pruned": lambda: self.prune_versions(now),
            "audit_purged": lambda: self.repo.purge_audit(now - self.s.audit_retention_s),
            "usage_rows": lambda: self.usage.rollup() if self.usage is not None else 0,
            "multipart_aborted": lambda: self.abort_stale_multipart(now),
        }
        done = {}
        for name, job in jobs.items():
            try:
                done[name] = job()
            except Exception:  # noqa: BLE001 - logged; the next run tries again
                log.exception("housekeeping: %s failed", name)
        return done

    def abort_stale_multipart(self, now: float) -> int:
        """Abort multipart uploads nothing will ever complete. Normally the
        expiry path aborts them; this catches orphans (the upload was created
        but the database write failed) and storage without lifecycle rules.
        Same job as the bucket's AbortIncompleteMultipartUpload rule."""
        if self.store is None:
            return 0
        cutoff = now - self.s.multipart_max_age_s
        aborted = 0
        for up in self.store.list_multipart_uploads(self.s.untrusted_bucket):
            if up["initiated"] < cutoff:
                self.store.abort_multipart(self.s.untrusted_bucket, up["key"], up["upload_id"])
                aborted += 1
        if aborted:
            metrics.MULTIPART_ABORTED.inc(aborted)
        return aborted

    def prune_versions(self, now: float) -> int:
        """Retention: old indexed versions beyond the tenant's keep_versions are
        deleted through the normal path (bytes released, objects purged)."""
        pruned = 0
        for rec in self.repo.versions_to_prune():
            msg = deletion_message(self.s.topics.deleted, rec.file_id, [rec], scope="version")
            if self.repo.transition(rec.file_id, [FileStatus.INDEXED], FileStatus.DELETED, outbox=[msg],
                                    version=rec.version, reason="pruned by retention policy",
                                    reason_code=ReasonCode.PRUNED, updated_at=now):
                pruned += 1
        return pruned
