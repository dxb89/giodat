"""File use cases: upload, versions, status, download, restore, delete.

Permissions (per file):
  owner   everything
  editor  upload new versions, restore, see history, download any version
  viewer  see status, download the current version
Users who can't see a file get 404 (existence is never leaked); users who can
see it but lack the permission get 403.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Optional

from . import artifacts, metrics
from .access import file_access, require_file
from .config import Settings
from .domain import (
    Conflict,
    FileRecord,
    FileStatus,
    Forbidden,
    InitRequest,
    NotFound,
    QuotaExceeded,
    ReasonCode,
    Role,
    Tenant,
    User,
    ValidationError,
    decode_cursor,
    download_content_type,
    encode_cursor,
    is_delayed,
    new_file_id,
    validate_init,
)
from .ending import end_file, end_version
from .messages import finalize_request, stage_message
from .ports import ObjectStore, Repo

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService

log = logging.getLogger(__name__)

DOWNLOADABLE = {FileStatus.SCANNED, FileStatus.EXTRACTED, FileStatus.INDEXED}
IN_FLIGHT = {FileStatus.PENDING, FileStatus.UPLOADED, FileStatus.SCANNED, FileStatus.EXTRACTED}


# Don't resume an upload that's about to be expired by the reconciler.
RESUME_MIN_REMAINING_S = 300


def _encode_cursor(rec: FileRecord, sort: str) -> str:
    key = [rec.filename.lower(), rec.file_id] if sort == "name" else [rec.updated_at, rec.file_id]
    return encode_cursor({"s": sort, "k": key})


def _decode_cursor(cursor: Optional[str], sort: str) -> Optional[tuple]:
    def read(data: dict) -> tuple:
        if data["s"] != sort or len(data["k"]) != 2:
            raise ValueError  # a cursor from the other sort order
        return tuple(data["k"])
    return decode_cursor(cursor, read)


class UploadService:
    def __init__(self, settings: Settings, repo: Repo, store: ObjectStore,
                 clock: Callable[[], float] = time.time, audit: Optional[AuditService] = None):
        self.s = settings
        self.repo = repo
        self.store = store
        self.clock = clock
        self.audit = audit

    def _public(self, rec: FileRecord) -> dict:
        """A file as the API shows it: with `delayed` (waiting in the pipeline longer than usual)."""
        return {**rec.public(), "delayed": is_delayed(rec, self.clock(), self.s.stuck_after_s)}

    def _reload(self, file_id: str, version: Optional[int] = None) -> FileRecord:
        """Re-read a record this request just wrote: gone means deleted concurrently (404, not a crash)."""
        rec = self.repo.get(file_id, version)
        if rec is None:
            raise NotFound("file not found")
        return rec

    def _audit(self, user: User, action: str, file_id: Optional[str], **details) -> None:
        if self.audit is not None:
            self.audit.record(user, action, file_id=file_id, **details)

    # ------------------------------------------------------------ access
    # the policy itself is in access.py (shared with sharing); these bind this service's repo
    def access(self, user: User, file_id: str) -> tuple[Role, FileRecord]:
        return file_access(self.repo, user, file_id)

    def _require(self, user: User, file_id: str, write: bool = False, owner: bool = False) -> tuple[Role, FileRecord]:
        return require_file(self.repo, user, file_id, write=write, owner=owner)

    # ------------------------------------------------------------ new file
    def init_upload(self, user: User, body: dict, idempotency_key: Optional[str]) -> dict:
        req = validate_init(InitRequest.from_json(body), self.s.max_file_bytes)
        replay = self._idempotent_replay(user, idempotency_key, req)
        if replay is not None:
            return replay

        # Re-adding a file whose upload never finished (closed tab, crash, lost
        # resume state): continue that upload rather than calling it a duplicate
        # (it has no bytes) or starting a second copy.
        pending = self.repo.find_pending_upload(user.user_id, req.sha256, req.filename)
        if (pending is not None and pending.tenant_id == user.tenant_id
                and (pending.expires_at or 0) > self.clock() + RESUME_MIN_REMAINING_S):
            self._audit(user, "file.upload_resumed", pending.file_id, version=1)
            return self._resume_body(pending)

        dup = self.repo.find_dedupe(user.user_id, req.sha256, req.filename)  # finished, live uploads only
        if dup:
            body = self._public(dup)
            body["deduplicated"] = True
            return body

        self._precheck_quota(user.tenant_id, req.size)
        now = self.clock()
        rec = FileRecord(
            file_id=new_file_id(), owner_id=user.user_id, tenant_id=user.tenant_id,
            filename=req.filename, mime=req.mime, size=req.size, sha256=req.sha256,
            idempotency_key=idempotency_key, uploaded_by=user.user_id, comment=req.comment,
            created_at=now, updated_at=now, expires_at=now + self.s.pending_ttl_s,
        )
        if req.size > self.s.multipart_threshold:
            rec.upload_id = self.store.create_multipart(self.s.untrusted_bucket, rec.object_key, rec.mime)
        try:
            self.repo.create(rec)
        except QuotaExceeded:
            self._abort(rec)
            raise
        except Conflict:
            # lost a race with a concurrent request carrying the same Idempotency-Key
            self._abort(rec)
            replay = self._idempotent_replay(user, idempotency_key, req)
            if replay is None:
                raise
            return replay
        except Exception:
            # e.g. the database is down or timed out: don't leave a multipart
            # upload behind that nothing points to (storage keeps it forever)
            self._abort_quietly(rec)
            raise
        self._audit(user, "file.upload_started", rec.file_id, version=1, filename=rec.filename, size=rec.size)
        return self._with_instructions(self._reload(rec.file_id, 1))

    # ------------------------------------------------------------ new version
    def new_version(self, user: User, file_id: str, body: dict, idempotency_key: Optional[str],
                    if_match: Optional[int]) -> dict:
        """Upload a new version. `if_match` is the latest version the client
        based its edit on; a mismatch (someone else uploaded meanwhile) is 409."""
        _, latest = self._require(user, file_id, write=True)
        req = validate_init(InitRequest.from_json(body), self.s.max_file_bytes)
        replay = self._idempotent_replay(user, idempotency_key, req, file_id=file_id)
        if replay is not None:
            return replay
        if if_match is not None and if_match != latest.version:
            raise Conflict(f"file changed: latest version is {latest.version}", code="version_conflict")
        if latest.current_version:
            current = self.repo.get(file_id, latest.current_version)
            if current and current.sha256 == req.sha256:
                body = self._public(current)
                body["unchanged"] = True  # identical to the current version: nothing to do
                return body

        self._precheck_quota(latest.tenant_id, req.size)
        now = self.clock()
        draft = FileRecord(
            file_id=file_id, owner_id=latest.owner_id, tenant_id=latest.tenant_id,
            filename=req.filename, mime=req.mime, size=req.size, sha256=req.sha256,
            idempotency_key=idempotency_key, uploaded_by=user.user_id, comment=req.comment,
            created_at=now, updated_at=now, expires_at=now + self.s.pending_ttl_s,
        )
        rec = self.repo.create_version(draft, expected_latest=if_match)
        if req.size > self.s.multipart_threshold:
            upload_id = self.store.create_multipart(self.s.untrusted_bucket, rec.object_key, rec.mime)
            try:
                self.repo.transition(file_id, [FileStatus.PENDING], FileStatus.PENDING, version=rec.version,
                                     upload_id=upload_id)
            except Exception:
                self._abort_quietly(replace(rec, upload_id=upload_id))  # not recorded: nothing else can abort it
                raise
            rec = self._reload(file_id, rec.version)
        self._audit(user, "version.upload_started", file_id, version=rec.version, size=rec.size)
        return self._with_instructions(rec)

    # ------------------------------------------------------------ helpers
    def _idempotent_replay(self, user: User, key: Optional[str], req: InitRequest,
                           file_id: Optional[str] = None) -> Optional[dict]:
        if not key:
            return None
        if len(key) > 128:
            raise ValidationError("Idempotency-Key too long")
        existing = self.repo.find_by_idempotency(user.user_id, key)
        if existing is None:
            return None
        if (existing.sha256 != req.sha256 or existing.size != req.size
                or (file_id is not None and existing.file_id != file_id)):
            raise Conflict("Idempotency-Key reused with a different file")
        return self._with_instructions(existing)

    def _abort(self, rec: FileRecord) -> None:
        if rec.upload_id:
            self.store.abort_multipart(self.s.untrusted_bucket, rec.object_key, rec.upload_id)

    def _abort_quietly(self, rec: FileRecord) -> None:
        """Best effort while another error is propagating; the housekeeping
        sweep and the bucket lifecycle rule catch anything this misses."""
        try:
            self._abort(rec)
        except Exception:  # noqa: BLE001 - don't mask the original error
            log.warning("couldn't abort multipart upload %s for %s", rec.upload_id, rec.file_id, exc_info=True)

    def used_bytes(self, user: User) -> int:
        """Bytes the caller's tenant has reserved against its quota."""
        return self.repo.reserved_bytes(user.tenant_id)

    def _precheck_quota(self, tenant_id: str, size: int) -> None:
        # cheap pre-check so we don't create a multipart upload for nothing;
        # the authoritative check-and-reserve is atomic inside the repo
        if self.repo.reserved_bytes(tenant_id) + size > self._quota(tenant_id):
            raise QuotaExceeded("tenant storage quota exceeded")

    def _quota(self, tenant_id: str) -> int:
        tenant = self.repo.get_tenant(tenant_id)
        if tenant is None:  # normally created on first login by IdentityService
            now = self.clock()
            self.repo.create_tenant(Tenant(tenant_id=tenant_id, name=tenant_id,
                                           quota_bytes=self.s.tenant_quota_bytes,
                                           created_at=now, updated_at=now))
            tenant = self.repo.get_tenant(tenant_id)
            if tenant is None:
                raise NotFound("tenant not found")  # created just now: only a concurrent purge gets here
        return tenant.quota_bytes

    def _part_size_problem(self, rec: FileRecord, listed: list[dict]) -> Optional[str]:
        n = self._num_parts(rec)
        if len(listed) != n:
            return f"expected {n} parts, got {len(listed)}"
        sizes = {p["n"]: p.get("size", 0) for p in listed}
        last = rec.size - (n - 1) * self.s.part_size
        for i in range(1, n):
            if sizes[i] != self.s.part_size:
                return f"part {i} is {sizes[i]} bytes, expected {self.s.part_size}"
        if sizes[n] != last:
            return f"last part is {sizes[n]} bytes, expected {last}"
        return None

    def _num_parts(self, rec: FileRecord) -> int:
        return max(1, math.ceil(rec.size / self.s.part_size))

    def _with_instructions(self, rec: FileRecord, only_parts: Optional[set[int]] = None) -> dict:
        body = self._public(rec)
        if rec.status != FileStatus.PENDING:
            return body
        ttl = self.s.presign_ttl_s
        expires_at = self.clock() + ttl
        if rec.upload_id:
            wanted = only_parts or set(range(1, self._num_parts(rec) + 1))
            body["upload"] = {
                "type": "multipart",
                "part_size": self.s.part_size,
                "num_parts": self._num_parts(rec),
                "parts": [
                    {"n": n, "url": self.store.presign_part(
                        self.s.untrusted_bucket, rec.object_key, rec.upload_id, n, ttl)}
                    for n in sorted(wanted)
                ],
                "expires_at": expires_at,
            }
        elif self.s.upload_method == "post":
            # multipart/form-data POST: send every `fields` entry, then the file
            # as the last field named "file". The signed policy pins key, type
            # and exact size, so oversized uploads are refused by the store.
            post = self.store.presign_post(
                self.s.untrusted_bucket, rec.object_key, rec.mime, rec.size, ttl,
                sha256=rec.sha256 if self.s.s3_sign_checksum else None)
            body["upload"] = {"type": "single", "method": "POST", "url": post["url"],
                              "fields": post["fields"], "expires_at": expires_at}
        else:
            url, headers = self.store.presign_put(
                self.s.untrusted_bucket, rec.object_key, rec.mime, ttl,
                sha256=rec.sha256 if self.s.s3_sign_checksum else None)
            body["upload"] = {"type": "single", "method": "PUT", "url": url,
                              "headers": headers, "expires_at": expires_at}
        return body

    # ------------------------------------------------------------ queries
    def _resume_body(self, rec: FileRecord) -> dict:
        """Upload instructions for a pending version: fresh presigned URLs, and
        for multipart only the parts storage doesn't have yet."""
        if not rec.upload_id:
            return self._with_instructions(rec)
        done = {p["n"] for p in self.store.list_parts(self.s.untrusted_bucket, rec.object_key, rec.upload_id)}
        missing = set(range(1, self._num_parts(rec) + 1)) - done
        body = self._with_instructions(rec, only_parts=missing or None)
        body["uploaded_parts"] = sorted(done)
        if not missing:
            body["upload"]["parts"] = []
        return body

    def status(self, user: User, file_id: str) -> dict:
        role, rec = self.access(user, file_id)
        if rec.status == FileStatus.PENDING and rec.uploaded_by == user.user_id:
            # only the uploader of the pending version gets (resumable) upload URLs
            body = self._resume_body(rec)
        else:
            body = self._public(rec)
        body["role"] = role.value
        if role != Role.OWNER:
            body["shared"] = True
        return body

    def versions(self, user: User, file_id: str) -> dict:
        self._require(user, file_id, write=True)
        history = self.repo.list_versions(file_id)
        return {"file_id": file_id,
                "current_version": history[0].current_version if history else None,
                "versions": [v.version_public() for v in history]}

    def download_url(self, user: User, file_id: str, version: Optional[int] = None) -> dict:
        role, latest = self.access(user, file_id)
        if version is None:
            version = latest.current_version
            if version is None:
                raise Conflict("file has no downloadable version yet")
        elif version != latest.current_version and not role.can_write:
            raise Forbidden("viewers can only download the current version")
        rec = self.repo.get(file_id, version)
        if rec is None or rec.status not in DOWNLOADABLE:
            raise Conflict(f"version {version} is not downloadable")
        url = self.store.presign_get(self.s.clean_bucket, rec.object_key, self.s.presign_ttl_s,
                                     filename=rec.filename, content_type=download_content_type(rec.mime))
        self._audit(user, "file.download", file_id, version=version)
        return {"url": url, "filename": rec.filename, "version": version,
                "expires_at": self.clock() + self.s.presign_ttl_s}

    # ------------------------------------------------------------ listing
    # GLOSSARY "Ready": a file is ready while it has a current version, whatever its newer versions are
    # doing; it's processing or failed (by its latest version) only while it has none.
    # group -> (latest version's statuses, has a current version)
    STATUS_GROUPS: dict[str, tuple[Optional[tuple[FileStatus, ...]], bool]] = {
        "processing": ((FileStatus.PENDING, FileStatus.UPLOADED, FileStatus.SCANNED, FileStatus.EXTRACTED), False),
        "ready": (None, True),
        # deleted: an earlier version ended and the last one was canceled; nothing usable either
        "failed": ((FileStatus.REJECTED, FileStatus.FAILED, FileStatus.EXPIRED, FileStatus.DELETED), False),
    }

    def list_files(self, user: User, scope: str = "all", status: Optional[str] = None, q: Optional[str] = None,
                   sort: str = "updated", limit: int = 50, cursor: Optional[str] = None) -> dict:
        if scope not in ("all", "mine", "shared"):
            raise ValidationError("scope must be all, mine or shared")
        if status is not None and status not in self.STATUS_GROUPS:
            raise ValidationError("status must be processing, ready or failed")
        if sort not in ("updated", "name"):
            raise ValidationError("sort must be updated or name")
        limit = max(1, min(int(limit), 200))
        after = _decode_cursor(cursor, sort)
        statuses, has_current = self.STATUS_GROUPS[status] if status else (None, None)
        rows = self.repo.list_files(user.tenant_id, user.user_id, scope=scope, statuses=statuses,
                                    has_current=has_current, q=(q or "").strip()[:200] or None, sort=sort,
                                    after=after, limit=limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        roles = self.repo.share_roles(user.user_id, [r.file_id for r in rows if r.owner_id != user.user_id])
        files = []
        for r in rows:
            body = self._public(r)
            body["role"] = Role.OWNER.value if r.owner_id == user.user_id else roles.get(r.file_id, "viewer")
            body["owner_id"] = r.owner_id
            files.append(body)
        next_cursor = _encode_cursor(rows[-1], sort) if more and rows else None
        return {"files": files, "next_cursor": next_cursor}

    def batch_status(self, user: User, file_ids: list[str]) -> dict:
        """Status of many files in one call (upload queues poll this). Files
        the caller can't see are listed as missing, not distinguished."""
        ids = list(dict.fromkeys(file_ids))
        if len(ids) > 100:
            raise ValidationError("at most 100 ids per request")
        # same rules as access(), in two queries instead of one or two per file
        recs = {fid: r for fid, r in self.repo.get_latest_many(ids).items()
                if not r.deleted and r.tenant_id == user.tenant_id}
        roles = self.repo.share_roles(user.user_id, [f for f, r in recs.items() if r.owner_id != user.user_id])
        found, missing = [], []
        for fid in ids:
            rec = recs.get(fid)
            role = Role.OWNER.value if rec and rec.owner_id == user.user_id else roles.get(fid)
            if rec is None or role is None:
                missing.append(fid)
                continue
            body = self._public(rec)
            body["role"] = role
            if role != Role.OWNER.value:
                body["shared"] = True
            found.append(body)
        return {"files": found, "missing": missing}

    # ------------------------------------------------------------ cancel
    def cancel(self, user: User, file_id: str) -> dict:
        """Cancel the caller's own pending upload. A brand-new file disappears
        (quota released); a pending new version is dropped and the current
        version stays."""
        _, rec = self._require(user, file_id, write=True)
        if rec.status != FileStatus.PENDING:
            raise Conflict("only uploads that haven't completed can be canceled", code="not_pending")
        if rec.uploaded_by != user.user_id:
            raise Forbidden("only the uploader can cancel this upload")
        # The database first, conditionally: verification may have finished since the check above,
        # and then the version is in the pipeline and its bytes must stay. The deleter removes the
        # bytes, from the outbox message.
        if rec.version == 1:
            end_file(self.repo, self.s, file_id, [rec], reason="upload canceled", reason_code=ReasonCode.CANCELED)
        elif not end_version(self.repo, self.s, rec, [FileStatus.PENDING], FileStatus.DELETED,
                             reason="upload canceled", reason_code=ReasonCode.CANCELED, now=self.clock()):
            raise Conflict("only uploads that haven't completed can be canceled", code="not_pending")
        self._audit(user, "upload.cancel", file_id, version=rec.version)
        return {"file_id": file_id, "version": rec.version, "status": "canceled"}

    # ------------------------------------------------------------ complete
    def complete(self, user: User, file_id: str, body: Optional[dict] = None) -> dict:
        _, rec = self._require(user, file_id, write=True)
        if rec.status != FileStatus.PENDING:
            return self._public(rec)
        if rec.uploaded_by != user.user_id:
            raise Forbidden("only the uploader can complete this version")

        # a retried complete (first response lost) finds the parts already assembled
        # and the multipart upload gone: skip straight to queueing verification
        if rec.upload_id and self.store.head(self.s.untrusted_bucket, rec.object_key) is None:
            listed = self.store.list_parts(self.s.untrusted_bucket, rec.object_key, rec.upload_id)
            have = {p["n"]: p["etag"] for p in listed}
            missing = [n for n in range(1, self._num_parts(rec) + 1) if n not in have]
            if missing:
                raise ValidationError(f"missing parts: {missing}", code="incomplete_upload")
            problem = self._part_size_problem(rec, listed)
            if problem:
                # presigned part URLs can't pin a size, so check before assembling anything;
                # the deleter aborts the upload (the deletion message carries its id)
                end_version(self.repo, self.s, rec, [FileStatus.PENDING], FileStatus.REJECTED,
                            reason=problem, reason_code=ReasonCode.PART_SIZES, now=self.clock())
                metrics.UPLOAD_REJECTED.inc(reason=ReasonCode.PART_SIZES)
                return self._public(self._reload(file_id, rec.version))
            parts = [{"n": n, "etag": have[n]} for n in sorted(have)]
            self.store.complete_multipart(self.s.untrusted_bucket, rec.object_key, rec.upload_id, parts)

        # Cheap existence check only. Size/checksum verification (which may
        # stream the whole object) happens in the finalizer worker, so a burst
        # of large uploads can't tie up API threads.
        if self.store.head(self.s.untrusted_bucket, rec.object_key) is None:
            # The storage event may have beaten us here: the finalizer verified (or rejected and
            # deleted) the object since we read the record. Then report that, not "not uploaded".
            current = self._reload(file_id, rec.version)
            if current.status != FileStatus.PENDING:
                return self._public(current)
            raise ValidationError("object not found in storage yet", code="not_uploaded")
        # the storage event may have verified or rejected it meanwhile (a rejected object is
        # removed later, by the deleter): report the version as it is now
        current = self._reload(file_id, rec.version)
        if current.status != FileStatus.PENDING:
            return self._public(current)
        self.repo.enqueue([finalize_request(self.s.topics.s3_events, rec.file_id, rec.version)])
        body = self._public(current)
        body["verification"] = "queued"  # poll GET /v1/uploads/{id}
        return body

    # ------------------------------------------------------------ restore
    def restore(self, user: User, file_id: str, version: int) -> dict:
        """Make an old version current again by creating a new version from it.
        Bytes and extracted chunks are copied server-side, so it skips
        scanning and extraction and goes straight to indexing."""
        _, latest = self._require(user, file_id, write=True)
        src = self.repo.get(file_id, version)
        if src is None or src.status != FileStatus.INDEXED:
            raise Conflict(f"version {version} can't be restored")
        if src.is_current:
            raise Conflict(f"version {version} is already current")
        if (self.store.head(self.s.clean_bucket, src.object_key) is None
                or artifacts.where(self.store, self.s, src) is None):
            raise Conflict(f"version {version} content is no longer available")

        self._precheck_quota(src.tenant_id, src.size)
        now = self.clock()
        rec = self.repo.create_version(FileRecord(
            file_id=file_id, owner_id=src.owner_id, tenant_id=src.tenant_id, filename=src.filename,
            mime=src.mime, size=src.size, sha256=src.sha256, uploaded_by=user.user_id,
            comment=f"restored from version {version}", created_at=now, updated_at=now,
            expires_at=now + self.s.pending_ttl_s))
        try:
            self.store.copy(self.s.clean_bucket, src.object_key, self.s.clean_bucket, rec.object_key)
            if not artifacts.copy(self.store, self.s, src, rec):
                raise LookupError("the source's artifact is gone")
        except Exception as exc:
            # not left pending with its bytes reserved until the pending TTL: ended now (its reservation
            # released, whatever was copied deleted), and the caller sees the error
            end_version(self.repo, self.s, rec, [FileStatus.PENDING], FileStatus.FAILED,
                        reason="copying the restored content failed", reason_code=ReasonCode.RESTORE_FAILED,
                        now=self.clock())
            if (self.store.head(self.s.clean_bucket, src.object_key) is None
                    or artifacts.where(self.store, self.s, src) is None):   # pruned meanwhile
                raise Conflict(f"version {version} content is no longer available") from exc
            raise
        msg = stage_message(self.s.topics.extracted, file_id, rec.version)
        self.repo.transition(file_id, [FileStatus.PENDING], FileStatus.EXTRACTED, outbox=[msg],
                             version=rec.version, updated_at=self.clock())   # copied: its bytes exist from now
        self._audit(user, "version.restore", file_id, version=rec.version, restored_from=version)
        return self._public(self._reload(file_id, rec.version))

    # ------------------------------------------------------------ activity
    def activity(self, user: User, file_id: str, limit: int = 50, cursor: Optional[str] = None) -> dict:
        """Who did what to this file: owner and editors only (viewers get 403, others 404)."""
        self._require(user, file_id, write=True)
        if self.audit is None:
            return {"events": [], "next_cursor": None}
        return self.audit.file_activity(user, file_id, limit=limit, cursor=cursor)

    # ------------------------------------------------------------ delete
    def delete_version(self, user: User, file_id: str, version: int) -> dict:
        self._require(user, file_id, owner=True)
        rec = self.repo.get(file_id, version)
        if rec is None or rec.status == FileStatus.DELETED:
            raise NotFound("version not found")
        if rec.is_current:
            raise Conflict("can't delete the current version; restore another one first or delete the file")
        if rec.status in IN_FLIGHT - {FileStatus.PENDING}:
            raise Conflict("version is still processing")
        # conditional: a pending version may have been verified since the check above, and must
        # not be reported deleted while it goes on to be indexed
        if not end_version(self.repo, self.s, rec, [rec.status], FileStatus.DELETED,
                           reason="deleted by owner", reason_code=ReasonCode.DELETED, now=self.clock()):
            raise Conflict("version changed meanwhile (it may be processing now); reload and try again",
                           code="not_pending")
        self._audit(user, "version.delete", file_id, version=version)
        return {"file_id": file_id, "version": version, "status": "deleted"}

    def delete(self, user: User, file_id: str) -> dict:
        try:
            _, rec = self._require(user, file_id, owner=True)
        except NotFound:
            latest = self.repo.get(file_id)
            if latest and latest.deleted and latest.owner_id == user.user_id \
                    and latest.tenant_id == user.tenant_id:
                return self._public(latest)  # idempotent
            raise
        versions = self.repo.list_versions(file_id)
        end_file(self.repo, self.s, file_id, versions, reason="deleted by owner")
        self._audit(user, "file.delete", file_id, versions=len(versions))
        return self._public(self._reload(file_id))
