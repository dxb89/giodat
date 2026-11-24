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
from .domain import STAGE_INPUT, STAGE_OF, FileRecord, FileStatus, ReasonCode, ValidationError, parse_object_key
from .ending import end_version
from .messages import stage_message, uploaded_message
from .obs import log_fields
from .outage import Ping, answers, stale_after_s
from .ports import FileRepo, ObjectInfo, ObjectStore, OutboxMessage, Publisher, Repo

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService
    from .billing import BillingService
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
        info = self.store.head(bucket, key)
        if info is None:
            # nothing arrived: past the deadline the upload is over, else not uploaded yet (or the
            # event raced ahead of storage). Bytes that did arrive are verified, deadline or not: a
            # lost event (a Kafka outage) mustn't turn a finished upload into an expired one.
            if rec.expires_at and rec.expires_at < self.clock():
                self._expire(rec)
                return self.repo.get(file_id, rec.version)
            return rec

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
        end_version(self.repo, self.s, rec, [FileStatus.PENDING], FileStatus.REJECTED,
                    reason=reason, reason_code=code, now=self.clock())
        return self.repo.get(rec.file_id, rec.version)

    def _expire(self, rec: FileRecord) -> None:
        # the deleter aborts the multipart upload (the message carries its id) and removes any bytes
        end_version(self.repo, self.s, rec, [FileStatus.PENDING], FileStatus.EXPIRED,
                    reason="upload not completed in time", reason_code=ReasonCode.EXPIRED, now=self.clock())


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
    - Nothing counts during an outage (ADR 23): while a stage's workers report a
      dependency down (a fresh flag, `outage.py`), or Kafka doesn't answer, files are
      re-published but neither counted nor failed. They wait it out and resume.
    """

    def __init__(self, settings: Settings, repo: Repo, finalizer: Finalizer,
                 clock: Callable[[], float] = time.time, kafka_ping: Optional[Ping] = None):
        self.s = settings
        self.repo = repo
        self.finalizer = finalizer
        self.clock = clock
        self.kafka_ping = kafka_ping
        # stages seen stalled, remembered across rounds: a re-sent file isn't "stale" again for
        # STUCK_AFTER_S, but the stall goes on until something moves past the stage or nothing waits.
        # In memory: a restarted reconciler sees the stall again within STUCK_AFTER_S, so StageStalled
        # may page that much later after a restart (WorkerDown covers the reconciler's own death).
        self._stalled: dict[str, bool] = {}

    def _stage_down(self, status: FileStatus, now: float) -> bool:
        return self.repo.stage_down_since(STAGE_OF[status], now - stale_after_s(self.s)) is not None

    def _stall(self, status: FileStatus, now: float, stale: list, busy: bool) -> bool:
        stage = STAGE_OF[status]
        if stale:
            stalled = not busy
        elif self._stalled.get(stage):  # remembered: still stalled while files wait and nothing moves
            stalled = bool(self.repo.list_stale(status, now, 1)) and \
                not self.repo.progressed_past(status, now - self.s.stuck_after_s)
        else:
            stalled = False
        self._stalled[stage] = stalled
        return stalled

    def _kafka_down(self) -> bool:
        return self.kafka_ping is not None and not answers(self.kafka_ping)

    def count_dead_letter(self, status: FileStatus, payload: dict) -> None:
        """A stage gave up on this file's message (DLQ): one failed attempt. Files only
        waiting in a backlog never get here, so they're never failed for it; nor during
        an outage (the stage's dependencies, or Kafka)."""
        if self._stage_down(status, self.clock()) or self._kafka_down():
            log.warning("not counting a dead letter for %s: %s is in an outage",
                        payload.get("file_id"), STAGE_OF[status])
            return
        rec = self.repo.get(payload["file_id"], payload.get("version"))
        if rec is not None and not rec.deleted and rec.status == status:
            self.repo.transition(rec.file_id, [status], status, version=rec.version, attempts=rec.attempts + 1)

    def _stage_topics(self) -> dict[FileStatus, str]:
        """Each pipeline stage's input status and the topic its worker reads (the re-send goes there)."""
        consumers = self.s.topics.consumers
        return {status: consumers[stage] for stage, status in STAGE_INPUT.items()}

    def run_once(self, limit: int = 500) -> dict[str, int]:
        counts = {"checked": 0, "finalized": 0, "expired": 0, "rejected": 0,
                  "stuck": 0, "backlog": 0, "outage": 0, "requeued": 0, "failed": 0, "finalize_error": 0}
        now = self.clock()
        for rec in self.repo.list_stale(FileStatus.PENDING, now - self.s.reconcile_after_s, limit):
            counts["checked"] += 1
            try:
                after = self.finalizer.finalize(rec.file_id, rec.version)
            except Exception:  # noqa: BLE001 - e.g. storage down: the stages below must still be walked
                counts["finalize_error"] += 1
                log.warning("couldn't finalize %s v%s; next round", rec.file_id, rec.version, exc_info=True)
                continue
            if after is None:
                continue
            if after.status == FileStatus.UPLOADED:
                counts["finalized"] += 1
            elif after.status == FileStatus.EXPIRED:
                counts["expired"] += 1
            elif after.status == FileStatus.REJECTED:
                counts["rejected"] += 1

        kafka_down: Optional[bool] = None  # pinged once, and only if some file waits
        for status, topic in self._stage_topics().items():
            stale = self.repo.list_stale(status, now - self.s.stuck_after_s, limit)
            busy = bool(stale) and self.repo.progressed_past(status, now - self.s.stuck_after_s)
            stage_down = self._stage_down(status, now)
            metrics.STAGE_OUTAGE.set(1 if stage_down else 0, stage=STAGE_OF[status])  # long-lived: StageOutageLong
            if stale and kafka_down is None:
                kafka_down = self._kafka_down()
            outage = bool(stale) and (bool(kafka_down) or stage_down)
            # files wait and nothing moved: an outage, a dead worker or lost messages (the StageStalled alert)
            metrics.STAGE_STALLED.set(1 if self._stall(status, now, stale, busy) else 0, stage=STAGE_OF[status])
            for rec in stale:
                counts["stuck"] += 1
                if outage:
                    counts["outage"] += 1  # waits it out: re-sent below, never counted or failed
                elif rec.attempts >= self.s.max_stage_attempts:
                    if end_version(self.repo, self.s, rec, [status], FileStatus.FAILED, now=now,
                                   reason_code=ReasonCode.STUCK,
                                   reason=f"stuck in {status.value} after {rec.attempts} retries"):
                        counts["failed"] += 1
                    continue
                elif busy:
                    counts["backlog"] += 1
                msg = uploaded_message(topic, rec) if status == FileStatus.UPLOADED else \
                    stage_message(topic, rec.file_id, rec.version)
                # same-status transition: bumps attempts (not in a backlog or an outage) + updated_at,
                # only if still stuck
                counted = not (busy or outage)
                if self.repo.transition(rec.file_id, [status], status, outbox=[msg], version=rec.version,
                                        attempts=rec.attempts + (1 if counted else 0), updated_at=now):
                    counts["requeued"] += 1
        if counts["outage"]:
            log.warning("%d file(s) wait out an outage: not counted, not failed", counts["outage"])
        for action in ("finalized", "expired", "rejected", "requeued", "backlog", "outage", "failed",
                       "finalize_error"):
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
                 usage: Optional[UsageService] = None, store: Optional[ObjectStore] = None,
                 billing: Optional[BillingService] = None):
        self.s = settings
        self.repo = repo
        self.clock = clock
        self.usage = usage
        self.store = store
        self.billing = billing
        self._exported = False

    def run_once(self) -> dict[str, int]:
        """Each job on its own: one failing (a timeout, storage down) must not skip the rest,
        or e.g. a stuck audit purge would stop usage rollups for good. Failed jobs are left out."""
        now = self.clock()
        jobs: dict[str, Callable[[], int]] = {
            "outbox_purged": lambda: self.repo.purge_outbox(now - self.s.outbox_retention_s),
            "idempotency_expired": lambda: self.repo.expire_idempotency_keys(now - self.s.idempotency_ttl_s),
            "versions_pruned": lambda: self.prune_versions(now),
            "audit_partitions_made": self.repo.ensure_audit_partitions,
            "audit_purged": lambda: self.repo.purge_audit(now - self.s.audit_retention_s),
            "usage_rows": lambda: self.usage.rollup() if self.usage is not None else 0,
            # after the rollup: closes last month once it's 3 days old (idempotent: once per tenant and period)
            "billing_closed": lambda: self.billing.close_due() if self.billing is not None else 0,
            "billing_pushed": lambda: self.billing.push_due() if self.billing is not None else 0,
            "billing_purged": lambda: self.billing.purge_old() if self.billing is not None else 0,
            "multipart_aborted": lambda: self.abort_stale_multipart(now),
        }
        if not self._exported:
            # a series exists only once it has a value: without these, a restart followed by runs that never complete
            # (or a job failing from the first) would leave both alerts nothing to fire on (the clock starts here)
            metrics.HOUSEKEEPING_COMPLETED.set(now)
            for name in jobs:
                metrics.HOUSEKEEPING_JOB_FAILED.inc(0, task=name)
            self._exported = True
        done = {}
        for name, job in jobs.items():
            try:
                done[name] = job()
            except Exception:  # noqa: BLE001 - logged and counted (HousekeepingJobFailing); the next run tries again
                log.exception("housekeeping: %s failed", name)
                metrics.HOUSEKEEPING_JOB_FAILED.inc(task=name)
        if len(done) == len(jobs):   # billing depends on every day's run: HousekeepingNotCompleting watches this
            metrics.HOUSEKEEPING_COMPLETED.set(self.clock())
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
            if end_version(self.repo, self.s, rec, [FileStatus.INDEXED], FileStatus.DELETED,
                           reason="pruned by retention policy", reason_code=ReasonCode.PRUNED, now=now):
                pruned += 1
        return pruned


class OrphanSweep:
    """Storage objects no live version backs (docs/RUNBOOK.md): left by a Postgres restore, or a deletion message
    lost. An operator's command, a dry run unless asked to delete (after a bad restore the "orphans" may be the data
    you need). Only keys the app makes are judged (a version's object, its artifact); anything else is reported,
    never touched. Objects younger than a day are left alone: an upload in flight can look orphaned for a moment.
    The quarantine isn't swept: it expires by itself."""

    BATCH = 500
    MIN_AGE_S = 86400   # an upload in flight can look orphaned for a moment: never judge anything younger

    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore, audit: Optional[AuditService] = None):
        self.s = settings
        self.repo = repo
        self.store = store
        self.audit = audit

    def run(self, delete: bool, clock: Callable[[], float] = time.time) -> dict:
        cutoff = clock() - self.MIN_AGE_S
        # shortcut: the report holds every orphan's key in memory; fine for thousands, stream it past a million
        report: dict = {"orphans": [], "deleted": 0, "unrecognised": 0, "recent": 0, "scanned": 0}
        deleted_in: dict[str, int] = {}
        try:
            for bucket in (self.s.untrusted_bucket, self.s.clean_bucket, self.s.artifacts_bucket):
                self._sweep(bucket, cutoff, delete, report, deleted_in)
        finally:   # a tenant's bytes deleted by an operator go on its record, even when the run fails midway
            for tenant_id, count in sorted(deleted_in.items()):
                if self.audit is not None:
                    self.audit.record_system(tenant_id, "storage.orphans_deleted", count=count)
        log.warning("orphan sweep: %d orphaned objects, %d deleted", len(report["orphans"]), report["deleted"],
                    extra=log_fields(unrecognised=report["unrecognised"], scanned=report["scanned"]))
        return report

    def _sweep(self, bucket: str, cutoff: float, delete: bool, report: dict, deleted_in: dict[str, int]) -> None:
        batch: list[tuple[str, tuple[str, str, int]]] = []
        for obj in self.store.list_objects(bucket):
            report["scanned"] += 1
            if obj["modified"] > cutoff:
                report["recent"] += 1
                continue
            version = _version_of(obj["key"])
            if version is None:
                report["unrecognised"] += 1
                continue
            batch.append((obj["key"], version))
            if len(batch) >= self.BATCH:
                self._judge(bucket, batch, delete, report, deleted_in)
                batch = []
        self._judge(bucket, batch, delete, report, deleted_in)

    def _judge(self, bucket: str, batch: list[tuple[str, tuple[str, str, int]]], delete: bool, report: dict,
               deleted_in: dict[str, int]) -> None:
        live = self.repo.live_versions([v for _, v in batch])
        for key, version in batch:
            if version in live:
                continue
            report["orphans"].append(f"{bucket}/{key}")
            if delete:
                self.store.delete(bucket, key)
                report["deleted"] += 1
                deleted_in[version[0]] = deleted_in.get(version[0], 0) + 1
                log.info("orphan sweep: deleted %s/%s", bucket, key)


def _version_of(key: str) -> Optional[tuple[str, str, int]]:
    """The version an object belongs to (its own key, or its artifact's), or None for a key the app doesn't make."""
    if key.startswith("artifacts/") and key.endswith("/chunks.json"):
        key = key[len("artifacts/"):-len("/chunks.json")]
    try:
        return parse_object_key(key)
    except ValidationError:
        return None
