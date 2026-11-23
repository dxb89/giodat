"""In-memory implementations of every port. Used by unit/integration tests and
handy for running the API locally without infrastructure."""
from __future__ import annotations

import base64
import copy
import dataclasses
import hashlib
import itertools
import math
import re
import threading
import time
import uuid
from datetime import date
from typing import Callable, Iterable, Iterator, Optional, Sequence
from urllib.parse import parse_qs, urlparse

from .. import metrics
from ..config import AUDIT_RETENTION_MIN_S, RateLimit
from ..domain import (
    ACTION_COUNTERS,
    COUNTERS,
    LLM_TOKENS_ACTION,
    SNAPSHOTS,
    Account,
    AccountStatus,
    Adjustment,
    AuditEvent,
    ClosedPeriod,
    Conflict,
    FileRecord,
    FileStatus,
    NotFound,
    QuotaExceeded,
    Share,
    Tenant,
    TenantStatus,
    UsageDay,
    day_bounds,
)
from ..obs import stamp
from ..ports import (
    ACCOUNT_UPDATABLE,
    FILE_UPDATABLE,
    TENANT_UPDATABLE,
    Decision,
    FacetBucket,
    Hit,
    Message,
    ObjectInfo,
    OutboxMessage,
    ScanResult,
)

EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
from ..domain import DEAD, PIPELINE  # noqa: E402


def _check_updatable(table: str, allowed: frozenset[str], fields: dict) -> None:
    unknown = set(fields) - allowed
    if unknown:  # as Postgres's: before the record is looked up
        raise ValueError(f"cannot update {table} fields: {unknown}")


# ------------------------------------------------------------------ storage
class MemoryObjectStore:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.checksums: dict[tuple[str, str], str] = {}  # store-verified sha256 (like S3)
        self.uploads: dict[str, dict] = {}
        self.stream_reads = 0
        self.lock = threading.Lock()
        self.modified: dict[tuple[str, str], float] = {}   # when each object was last written (list_objects)

    def _put(self, bucket: str, key: str, value: tuple[bytes, str]) -> None:
        self.objects[(bucket, key)] = value
        self.modified[(bucket, key)] = time.time()

    def list_objects(self, bucket: str) -> Iterator[dict]:
        for (b, k), (data, _) in sorted(list(self.objects.items())):
            if b == bucket:
                yield {"key": k, "size": len(data), "modified": self.modified.get((b, k), 0.0)}

    def ping(self, timeout: float, bucket: str) -> None:
        if getattr(self, "down", False):
            raise ConnectionError("storage is down")

    # presigned URLs are opaque strings; tests "use" them via upload_url()
    def presign_put(self, bucket: str, key: str, content_type: str, expires_s: int,
                    sha256: Optional[str] = None) -> tuple[str, dict]:
        url = f"memory://{bucket}/{key}?op=put&ct={content_type}&ttl={expires_s}"
        headers = {"Content-Type": content_type}
        if sha256:
            url += f"&sha256={sha256}"
            headers["x-amz-checksum-sha256"] = base64.b64encode(bytes.fromhex(sha256)).decode()
        return url, headers

    def presign_post(self, bucket: str, key: str, content_type: str, size: int, expires_s: int,
                     sha256: Optional[str] = None) -> dict:
        fields = {"key": key, "Content-Type": content_type, "x-policy-size": str(size)}
        if sha256:
            fields["x-amz-checksum-sha256"] = base64.b64encode(bytes.fromhex(sha256)).decode()
        return {"url": f"memory-post://{bucket}", "fields": fields}

    def upload_post(self, post: dict, data: bytes, content_type: Optional[str] = None) -> None:
        """Test helper emulating S3's POST-policy enforcement."""
        f = post["fields"]
        if content_type is not None and content_type != f["Content-Type"]:
            raise ValueError("AccessDenied: Content-Type does not match policy")
        if len(data) > int(f["x-policy-size"]):
            raise ValueError("EntityTooLarge")
        if len(data) < int(f["x-policy-size"]):
            raise ValueError("EntityTooSmall")
        bucket = post["url"].split("://", 1)[1]
        if "x-amz-checksum-sha256" in f:
            if base64.b64encode(hashlib.sha256(data).digest()).decode() != f["x-amz-checksum-sha256"]:
                raise ValueError("BadDigest")
            self.checksums[(bucket, f["key"])] = hashlib.sha256(data).hexdigest()
        self._put(bucket, f["key"], (data, f["Content-Type"]))

    def presign_get(self, bucket: str, key: str, expires_s: int, filename: Optional[str] = None,
                    content_type: Optional[str] = None) -> str:
        from urllib.parse import quote

        from .http_headers import content_disposition
        url = f"memory-download://{bucket}/{key}?op=get&ttl={expires_s}"
        if filename:
            url += "&response-content-disposition=" + quote(content_disposition(filename), safe="")
        if content_type:
            url += "&response-content-type=" + quote(content_type, safe="")
        return url

    def create_multipart(self, bucket: str, key: str, content_type: str) -> str:
        upload_id = uuid.uuid4().hex
        self.uploads[upload_id] = {"bucket": bucket, "key": key, "ct": content_type, "parts": {},
                                   "initiated": getattr(self, "clock", time.time)()}
        return upload_id

    def list_multipart_uploads(self, bucket: str) -> Iterator[dict]:
        for upload_id, up in list(self.uploads.items()):
            if up["bucket"] == bucket:
                yield {"key": up["key"], "upload_id": upload_id, "initiated": up["initiated"]}

    def presign_part(self, bucket: str, key: str, upload_id: str, part_no: int, expires_s: int) -> str:
        return f"memory://{bucket}/{key}?op=part&upload_id={upload_id}&n={part_no}"

    def list_parts(self, bucket: str, key: str, upload_id: str) -> list[dict]:
        up = self.uploads.get(upload_id)
        if not up:
            return []
        return [{"n": n, "etag": hashlib.md5(d).hexdigest(), "size": len(d)}
                for n, d in sorted(up["parts"].items())]

    def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[dict]) -> None:
        up = self.uploads.pop(upload_id)
        data = b"".join(up["parts"][p["n"]] for p in sorted(parts, key=lambda p: p["n"]))
        self._put(bucket, key, (data, up["ct"]))

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        self.uploads.pop(upload_id, None)

    def head(self, bucket: str, key: str) -> Optional[ObjectInfo]:
        obj = self.objects.get((bucket, key))
        if not obj:
            return None
        return ObjectInfo(size=len(obj[0]), etag=hashlib.md5(obj[0]).hexdigest(),
                          sha256=self.checksums.get((bucket, key)))

    def iter_bytes(self, bucket: str, key: str, chunk_size: int = 1 << 20) -> Iterator[bytes]:
        self.stream_reads += 1
        data = self.get_bytes(bucket, key)
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]

    def get_bytes(self, bucket: str, key: str) -> bytes:
        try:
            return self.objects[(bucket, key)][0]
        except KeyError:
            raise FileNotFoundError(f"{bucket}/{key}") from None

    def put_bytes(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        self._put(bucket, key, (bytes(data), content_type))

    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        self._put(dst_bucket, dst_key, self.objects[(src_bucket, src_key)])
        if (src_bucket, src_key) in self.checksums:
            self.checksums[(dst_bucket, dst_key)] = self.checksums[(src_bucket, src_key)]

    def delete(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)
        self.checksums.pop((bucket, key), None)

    # --- test helpers emulating a client using presigned URLs
    def upload_url(self, url: str, data: bytes) -> None:
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        bucket, key = u.netloc, u.path.lstrip("/")
        if q["op"] == "put":
            if "sha256" in q:  # signed checksum: the store rejects bad bytes at upload time
                if hashlib.sha256(data).hexdigest() != q["sha256"]:
                    raise ValueError("BadDigest: checksum does not match")
                self.checksums[(bucket, key)] = q["sha256"]
            self._put(bucket, key, (data, q.get("ct", "")))
        elif q["op"] == "part":
            self.uploads[q["upload_id"]]["parts"][int(q["n"])] = data
        else:
            raise ValueError("not an upload URL")

    def keys(self, bucket: str) -> list[str]:
        return sorted(k for b, k in self.objects if b == bucket)


# ------------------------------------------------------------------ database
_HEAD_FIELDS = ("owner_id", "tenant_id", "acl", "current_version", "deleted")


class MemoryRepo:
    """Mirrors the Postgres schema: `heads` ~ files, `versions` ~ file_versions."""

    def __init__(self) -> None:
        self.heads: dict[str, dict] = {}
        self.versions: dict[tuple[str, int], FileRecord] = {}
        self.outbox: list[OutboxMessage] = []
        self.sent: set[int] = set()
        self.sent_at: dict[int, float] = {}
        self.created_at: dict[int, float] = {}
        self._ids = itertools.count(1)
        self.lock = threading.RLock()
        self.tenants: dict[str, Tenant] = {}
        self.accounts: dict[str, Account] = {}
        self.shares: dict[tuple[str, str], Share] = {}
        self.audit: list = []
        self._audit_ids = itertools.count(1)
        self.usage: dict = {}
        self.ai_tokens: dict[tuple[str, str, str], tuple[int, int]] = {}   # (tenant, day, model) -> (in, out)
        self.seats: dict[tuple[str, str], set[str]] = {}                   # (tenant, period) -> users who acted
        self.erased_seat: dict[str, tuple[str, str]] = {}  # user -> (their erased seat, erased on): users' 019 columns
        self.adjustments: list[Adjustment] = []
        self.billing: dict[tuple[str, str], ClosedPeriod] = {}             # (tenant, period) -> frozen
        self.stage_outages: dict[str, tuple[float, float]] = {}  # stage -> (down_since, seen_at)
        # (file_id, version) -> when its status last *changed* (Postgres: file_versions.status_changed_at)
        self.status_changed: dict[tuple[str, int], float] = {}
        # (file_id, version) -> when its bytes were in storage (Postgres: file_versions.uploaded_at, ADR 62)
        self.uploaded_at: dict[tuple[str, int], float] = {}
        # (file_id, version) -> when it went from live to dead (Postgres: file_versions.ended_at, ADR 62)
        self.ended_at: dict[tuple[str, int], float] = {}

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError(f"{type(self).__name__} is down")

    def ping_read(self, timeout: float) -> None:
        if getattr(self, "read_down", False):  # one store here: the "replica" is down only when a test says so
            raise ConnectionError("read replica is down")

    # ---------------------------------------------------------------- stage outages
    def mark_stage_down(self, stage: str, now: float, fresh_after: float) -> None:
        with self.lock:
            row = self.stage_outages.get(stage)
            since = row[0] if row and row[1] > fresh_after else now
            self.stage_outages[stage] = (since, now)

    def clear_stage_down(self, stage: str) -> None:
        with self.lock:
            self.stage_outages.pop(stage, None)

    def stage_down_since(self, stage: str, fresh_after: float) -> Optional[float]:
        with self.lock:
            row = self.stage_outages.get(stage)
            return row[0] if row and row[1] > fresh_after else None

    # ---------------------------------------------------------------- admin queries
    def list_accounts(self, tenant_id: str, *, status: Optional[str] = None, q: Optional[str] = None,
                      after: Optional[str] = None, limit: int = 50) -> list[Account]:
        q = (q or "").lower()
        with self.lock:
            rows = sorted((a for a in self.accounts.values()
                           if a.tenant_id == tenant_id
                           and (status is None or a.status.value == status)
                           and (after is None or a.user_id > after)
                           and (not q or q in (a.email or "").lower() or q in a.display_name.lower()
                                or q in a.user_id.lower())), key=lambda a: a.user_id)
            return [copy.deepcopy(a) for a in rows[:limit]]

    def list_tenants(self, *, q: Optional[str] = None, status: Optional[str] = None, after: Optional[str] = None,
                     limit: int = 50) -> list[Tenant]:
        q = (q or "").lower()
        with self.lock:
            rows = sorted((t for t in self.tenants.values()
                           if (status is None or t.status.value == status)
                           and (after is None or t.tenant_id > after)
                           and (not q or q in t.tenant_id.lower() or q in t.name.lower())),
                          key=lambda t: t.tenant_id)
            return [copy.deepcopy(t) for t in rows[:limit]]

    def tenant_stats(self, tenant_id: str) -> dict:
        with self.lock:
            live = {f for f, h in self.heads.items() if h["tenant_id"] == tenant_id and not h["deleted"]}
            accounts = [a for a in self.accounts.values() if a.tenant_id == tenant_id]
            t = self.tenants.get(tenant_id)
            return {
                "files": len(live),
                "versions": sum(1 for (f, _), v in self.versions.items() if f in live and v.status not in DEAD),
                "users_active": sum(1 for a in accounts if a.status.value == "active"),
                "users_deactivated": sum(1 for a in accounts if a.status.value == "deactivated"),
                "storage_bytes": t.used_bytes if t else 0,
            }

    def settle_storage(self, since: date, until: date) -> int:
        with self.lock:
            rows = [r for r in self.usage.values() if since.isoformat() <= r.day <= until.isoformat()]
            for r in rows:  # as Postgres: lowered to the bytes held at the day's end, never raised
                end = day_bounds(date.fromisoformat(r.day))[1]
                held = sum(v.size for (f, n), v in self.versions.items()
                           if self.heads[f]["tenant_id"] == r.tenant_id and self._held_at(f, n, v, end))
                r.storage_bytes = min(r.storage_bytes, held)
            return len(rows)

    def _held_at(self, f: str, n: int, v: FileRecord, end: float) -> bool:
        # as Postgres's _SETTLE_SQL: bytes arrived before `end` and not ended by then
        dead = v.status in DEAD
        has_bytes = not dead and v.status != FileStatus.PENDING   # only these may use updated_at as their arrival
        arrived = self.uploaded_at.get((f, n), v.updated_at if has_bytes else None)
        ended = self.ended_at.get((f, n))
        return arrived is not None and arrived < end and (not dead or (ended is not None and ended >= end))

    def rollup_usage(self, day: date, snapshot: bool) -> int:
        start, end = day_bounds(day)
        key_day = day.isoformat()
        with self.lock:
            counts: dict = {}
            for e in self.audit:
                if start <= e.created_at < end:
                    c = counts.setdefault(e.tenant_id, {k: 0 for k in COUNTERS})
                    if e.action in ACTION_COUNTERS:
                        c[ACTION_COUNTERS[e.action]] += 1
                    if e.action == LLM_TOKENS_ACTION:
                        c["llm_tokens"] += int(e.details.get("tokens", 0) or 0)
            rows = 0
            for tid, tenant in self.tenants.items():
                if tenant.created_at >= end:  # as Postgres: no row for a day before the tenant existed
                    continue
                row = self.usage.get((tid, key_day))
                new = row is None
                row = row or UsageDay(tenant_id=tid, day=key_day)
                for k, v in counts.get(tid, {k: 0 for k in COUNTERS}).items():
                    setattr(row, k, v)
                if snapshot or new:  # as Postgres: a snapshot run writes the live ones, a re-roll's new row the
                    stats = self.tenant_stats(tid)  # live counts and storage 0 (billed: never estimated, ADR 62)
                    row.storage_bytes = stats["storage_bytes"] if snapshot else 0
                    row.files, row.versions, row.users = stats["files"], stats["versions"], stats["users_active"]
                self.usage[(tid, key_day)] = row
                rows += 1
            # billing's AI meters (per model, input and output apart) and seats, as the Postgres rollup
            for key in [k for k in self.ai_tokens if k[1] == key_day]:
                del self.ai_tokens[key]
            for e in self.audit:
                if not (start <= e.created_at < end):
                    continue
                if e.action == LLM_TOKENS_ACTION and "model" in e.details:
                    i, o = self.ai_tokens.get((e.tenant_id, key_day, e.details["model"]), (0, 0))
                    self.ai_tokens[(e.tenant_id, key_day, e.details["model"])] = (
                        i + int(e.details.get("input_tokens", 0)), o + int(e.details.get("output_tokens", 0)))
                acct = self.accounts.get(e.actor_id)
                # a purged user by their erased seat; a purge without one (still running, or before 019): never by id
                if acct is not None and acct.tenant_id == e.tenant_id and (
                        e.actor_id in self.erased_seat or acct.purge_requested_at is None):
                    seat = self.erased_seat.get(e.actor_id, (e.actor_id, ""))[0]
                    self.seats.setdefault((e.tenant_id, day.strftime("%Y-%m")), set()).add(seat)
            return rows

    # ---------------------------------------------------------------- billing
    def tenant_ids_created_before(self, before: float) -> list[str]:
        with self.lock:
            return sorted(t.tenant_id for t in self.tenants.values() if t.created_at < before)

    def close_billing_period(self, closed: ClosedPeriod) -> bool:
        with self.lock:
            if (closed.tenant_id, closed.period) in self.billing:
                return False
            self.billing[(closed.tenant_id, closed.period)] = copy.deepcopy(closed)
            return True

    def get_billing_period(self, tenant_id: str, period: str) -> Optional[ClosedPeriod]:
        with self.lock:
            p = self.billing.get((tenant_id, period))
            return copy.deepcopy(p) if p else None

    def list_ai_tokens(self, tenant_id: str, since: str, until: str) -> dict[str, tuple[int, int]]:
        with self.lock:
            out: dict[str, tuple[int, int]] = {}
            for (tid, d, model), (i, o) in self.ai_tokens.items():
                if tid == tenant_id and since <= d <= until:
                    a, b = out.get(model, (0, 0))
                    out[model] = (a + i, b + o)
            return out

    def list_seats(self, tenant_id: str, period: str) -> list[tuple[Optional[str], Optional[str]]]:
        with self.lock:
            erased_on = dict(self.erased_seat.values())
            seats = self.seats.get((tenant_id, period), set())
            named: list[tuple[Optional[str], Optional[str]]] = [(u, None) for u in sorted(seats - set(erased_on))]
            return named + [(None, d) for d in sorted(erased_on[s] for s in seats & set(erased_on))]

    def erase_seats(self, user_id: str, on: str) -> int:
        with self.lock:
            if user_id not in self.accounts:
                return 0
            seat, day = self.erased_seat.setdefault(user_id, (f"erased-{uuid.uuid4()}", on))
            n = 0
            for users in self.seats.values():
                if user_id in users:
                    users.discard(user_id)
                    if seat not in users:
                        users.add(seat)
                        n += 1
            for p in self.billing.values():
                for i, u in enumerate(p.seat_list):
                    if u == user_id:
                        p.seat_list[i], p.seat_erased_on[i] = None, day
                        n += 1
            return n

    def add_adjustment(self, adjustment: Adjustment) -> None:
        with self.lock:
            self.adjustments.append(copy.deepcopy(adjustment))

    def list_adjustments(self, tenant_id: str, period: str) -> list[Adjustment]:
        with self.lock:
            return [copy.deepcopy(a) for a in self.adjustments if (a.tenant_id, a.period) == (tenant_id, period)]

    def unpushed_billing_periods(self) -> list[tuple[ClosedPeriod, Optional[str]]]:
        with self.lock:
            return [(copy.deepcopy(p), getattr(self.tenants.get(p.tenant_id), "billing_customer_id", None))
                    for p in sorted(self.billing.values(), key=lambda p: (p.closed_at, p.tenant_id))
                    if p.pushed_at is None]

    def list_billing_periods(self, tenant_id: Optional[str] = None, period: Optional[str] = None,
                             ) -> list[ClosedPeriod]:
        with self.lock:
            rows = [p for p in self.billing.values()
                    if (tenant_id is None or p.tenant_id == tenant_id) and (period is None or p.period == period)]
            rows.sort(key=lambda p: (p.tenant_id, p.period) if period else (p.period,), reverse=period is None)
            return [dataclasses.replace(copy.deepcopy(p), seat_list=[], seat_erased_on=[]) for p in rows]

    def mark_billing_pushed(self, tenant_id: str, period: str, at: float) -> None:
        with self.lock:
            p = self.billing.get((tenant_id, period))
            if p is not None and p.pushed_at is None:
                p.pushed_at = at

    def purge_billing(self, closed_before: float) -> int:
        with self.lock:
            gone = {k for k, p in self.billing.items() if p.closed_at < closed_before}
            for k in gone:
                del self.billing[k]
            self.adjustments = [a for a in self.adjustments if (a.tenant_id, a.period) not in gone]
            return len(gone)

    def list_usage(self, tenant_id: Optional[str], since: str, until: str) -> list:
        with self.lock:
            rows = [r for (tid, d), r in self.usage.items()
                    if since <= d <= until and (tenant_id is None or tid == tenant_id)]
            if tenant_id is not None:
                return [copy.deepcopy(r) for r in sorted(rows, key=lambda r: r.day)]
            summed: dict = {}
            for r in rows:
                s = summed.setdefault(r.day, UsageDay(tenant_id="*", day=r.day))
                for k in COUNTERS + SNAPSHOTS:
                    setattr(s, k, getattr(s, k) + getattr(r, k))
            return [summed[d] for d in sorted(summed)]

    # ---------------------------------------------------------------- audit
    def add_audit(self, event: AuditEvent) -> None:
        with self.lock:
            e = copy.deepcopy(event)
            e.id = next(self._audit_ids)
            self.audit.append(e)

    def list_audit(self, tenant_id: str, *, before_id: Optional[int] = None, limit: int = 50,
                   file_id: Optional[str] = None, actor_id: Optional[str] = None, action: Optional[str] = None,
                   since: Optional[float] = None, until: Optional[float] = None) -> list:
        with self.lock:
            out = [e for e in reversed(self.audit)
                   if e.tenant_id == tenant_id
                   and (before_id is None or e.id < before_id)
                   and (file_id is None or e.file_id == file_id)
                   and (actor_id is None or e.actor_id == actor_id)
                   and (action is None or e.action == action)
                   and (since is None or e.created_at >= since)
                   and (until is None or e.created_at < until)]
            return [copy.deepcopy(e) for e in out[:limit]]

    def purge_audit(self, created_before: float) -> int:
        if created_before > time.time() - AUDIT_RETENTION_MIN_S:   # as Postgres's functions refuse it (migration 023)
            raise ValueError(f"audit rows younger than {AUDIT_RETENTION_MIN_S // 86400} days are kept")
        with self.lock:
            before = len(self.audit)
            self.audit = [e for e in self.audit if e.created_at >= created_before]
            return before - len(self.audit)

    def ensure_audit_partitions(self) -> int:
        return 0  # nothing partitioned in memory: what purge_audit removes is the same either way

    # ---------------------------------------------------------------- helpers
    def _view(self, v: FileRecord) -> FileRecord:
        head = self.heads[v.file_id]
        out = copy.deepcopy(v)
        out.acl = list(head["acl"])
        out.current_version = head["current_version"]
        out.deleted = head["deleted"]
        return out

    def _latest(self, file_id: str) -> Optional[FileRecord]:
        head = self.heads.get(file_id)
        if not head:
            return None
        return self.versions.get((file_id, head["next_version"] - 1))

    def _head_latest(self, file_id: str) -> FileRecord:
        """Latest version of a file known to have a head (every head has at least version 1)."""
        rec = self._latest(file_id)
        assert rec is not None, file_id
        return rec

    def _push(self, m: OutboxMessage) -> None:
        msg_id = next(self._ids)
        msg = OutboxMessage(m.topic, m.key, stamp(copy.deepcopy(m.payload)), msg_id)
        self.created_at[msg_id] = time.time()
        self.outbox.append(msg)

    def _reserve(self, rec: FileRecord) -> None:
        tenant = self.tenants.get(rec.tenant_id)
        if tenant is None:
            raise ValueError(f"tenant {rec.tenant_id} does not exist")
        if tenant.used_bytes + rec.size > tenant.quota_bytes:
            raise QuotaExceeded("tenant storage quota exceeded")
        tenant.used_bytes += rec.size

    def _release(self, v: FileRecord) -> None:
        t = self.tenants.get(v.tenant_id)
        if t:
            t.used_bytes = max(0, t.used_bytes - v.size)

    def _idem_taken(self, rec: FileRecord) -> bool:
        return bool(rec.idempotency_key) and any(
            v.uploaded_by == rec.uploaded_by and v.idempotency_key == rec.idempotency_key
            for v in self.versions.values())

    @property
    def files(self) -> dict[str, FileRecord]:
        """Test convenience: latest version of every file."""
        with self.lock:
            return {fid: self._view(self._head_latest(fid)) for fid in self.heads}

    # ---------------------------------------------------------------- files
    def create(self, rec: FileRecord) -> None:
        with self.lock:
            if rec.file_id in self.heads:
                raise Conflict("duplicate file_id")
            if self._idem_taken(rec):
                raise Conflict("duplicate idempotency key")
            self._reserve(rec)
            v = copy.deepcopy(rec)
            v.version = 1
            self.heads[rec.file_id] = {"owner_id": rec.owner_id, "tenant_id": rec.tenant_id, "acl": [],
                                       "current_version": None, "next_version": 2, "deleted": False,
                                       "created_at": rec.created_at}
            self.versions[(rec.file_id, 1)] = v

    def create_version(self, rec: FileRecord, expected_latest: Optional[int] = None) -> FileRecord:
        with self.lock:
            head = self.heads.get(rec.file_id)
            if head is None or head["deleted"]:
                raise NotFound("file not found")
            latest = head["next_version"] - 1
            if expected_latest is not None and expected_latest != latest:
                raise Conflict(f"file changed: latest version is {latest}")
            if self._idem_taken(rec):
                raise Conflict("duplicate idempotency key")
            self._reserve(rec)
            v = copy.deepcopy(rec)
            v.version = head["next_version"]
            v.owner_id, v.tenant_id = head["owner_id"], head["tenant_id"]
            head["next_version"] += 1
            self.versions[(rec.file_id, v.version)] = v
            return self._view(v)

    def live_versions(self, keys: Sequence[tuple[str, str, int]]) -> set[tuple[str, str, int]]:
        with self.lock:
            out = set()
            for tenant, file_id, version in keys:
                v = self.versions.get((file_id, version))
                if v is not None and v.tenant_id == tenant and v.status not in DEAD:
                    out.add((tenant, file_id, version))
            return out

    def get(self, file_id: str, version: Optional[int] = None) -> Optional[FileRecord]:
        with self.lock:
            v = self._latest(file_id) if version is None else self.versions.get((file_id, version))
            return self._view(v) if v else None

    def get_latest_many(self, file_ids: Sequence[str]) -> dict[str, FileRecord]:
        with self.lock:
            return {fid: self._view(v) for fid in file_ids if (v := self._latest(fid))}

    def list_versions(self, file_id: str) -> list[FileRecord]:
        with self.lock:
            vs = [v for (f, _), v in self.versions.items() if f == file_id]
            return [self._view(v) for v in sorted(vs, key=lambda v: -v.version)]

    def find_by_idempotency(self, user_id: str, key: str) -> Optional[FileRecord]:
        with self.lock:
            for v in self.versions.values():
                if v.uploaded_by == user_id and v.idempotency_key == key:
                    return self._view(v)
        return None

    def find_dedupe(self, owner_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        with self.lock:
            live = [v for v in self.versions.values()
                    if v.owner_id == owner_id and v.sha256 == sha256 and v.filename == filename
                    and v.status not in DEAD
                    and v.status != FileStatus.PENDING and not self.heads[v.file_id]["deleted"]
                    and self.heads[v.file_id]["current_version"] in (None, v.version)]
            return self._view(max(live, key=lambda v: v.created_at)) if live else None

    def find_pending_upload(self, user_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        with self.lock:
            mine = [v for v in self.versions.values()
                    if v.version == 1 and v.uploaded_by == user_id and v.sha256 == sha256
                    and v.filename == filename and v.status == FileStatus.PENDING
                    and not self.heads[v.file_id]["deleted"]]
            return self._view(max(mine, key=lambda v: v.created_at)) if mine else None

    def reserved_bytes(self, tenant_id: str) -> int:
        with self.lock:
            t = self.tenants.get(tenant_id)
            return t.used_bytes if t else 0

    def transition(self, file_id: str, from_statuses: Iterable[FileStatus], to_status: FileStatus,
                   outbox: Sequence[OutboxMessage] = (), version: Optional[int] = None, **fields) -> bool:
        _check_updatable("file_versions", FILE_UPDATABLE, fields)
        fields.setdefault("updated_at", time.time())   # as Postgres: a status change is stamped
        with self.lock:
            v = self._latest(file_id) if version is None else self.versions.get((file_id, version))
            if v is None or v.status not in set(from_statuses):
                return False
            if v.status != to_status and "attempts" not in fields:
                v.attempts = 0
            if v.status != to_status:
                self.status_changed[(v.file_id, v.version)] = fields["updated_at"]
            if v.status == FileStatus.PENDING and to_status not in DEAD and to_status != v.status:
                self.uploaded_at[(v.file_id, v.version)] = fields["updated_at"]
            if v.status not in DEAD and to_status in DEAD:
                self._release(v)
                self.ended_at[(v.file_id, v.version)] = fields["updated_at"]
                if v.status != FileStatus.PENDING:  # as Postgres's _ARRIVAL_OR_OLD_UPDATE: the old updated_at
                    self.uploaded_at.setdefault((v.file_id, v.version), v.updated_at)
            v.status = to_status
            for k, val in fields.items():
                setattr(v, k, val)
            if to_status == FileStatus.INDEXED:
                head = self.heads[file_id]
                head["current_version"] = max(head["current_version"] or 0, v.version)
            for m in outbox:
                self._push(m)
        metrics.FILE_TRANSITIONS.inc(to=to_status.value)
        return True

    def delete_file(self, file_id: str, outbox: Sequence[OutboxMessage] = (), reason: str = '',
                    reason_code: str = 'deleted') -> bool:
        with self.lock:
            head = self.heads.get(file_id)
            if head is None or head["deleted"]:
                return False
            head["deleted"] = True
            now = time.time()
            for (f, _), v in self.versions.items():
                if f == file_id and v.status != FileStatus.DELETED:
                    if v.status not in DEAD:
                        self._release(v)
                        self.ended_at[(f, v.version)] = now
                        if v.status != FileStatus.PENDING:  # as Postgres: the old updated_at
                            self.uploaded_at.setdefault((f, v.version), v.updated_at)
                    v.status = FileStatus.DELETED
                    v.reason = reason or v.reason
                    v.reason_code = reason_code
                    v.updated_at = now
            for m in outbox:
                self._push(m)
        metrics.FILE_TRANSITIONS.inc(to=FileStatus.DELETED.value)
        return True

    def enqueue(self, outbox: Sequence[OutboxMessage]) -> None:
        with self.lock:
            for m in outbox:
                self._push(m)

    def list_indexed(self, after: Optional[str] = None, limit: int = 500) -> list[FileRecord]:
        with self.lock:
            ids = sorted(fid for fid, h in self.heads.items()
                         if not h["deleted"] and h["current_version"] and (after is None or fid > after))
            return [self._view(self.versions[(fid, self.heads[fid]["current_version"])]) for fid in ids[:limit]]

    def progressed_past(self, status: FileStatus, since: float) -> bool:
        later = PIPELINE[PIPELINE.index(status) + 1:]
        with self.lock:
            return any(v.status in later and self.status_changed.get((v.file_id, v.version), v.updated_at) > since
                       for v in self.versions.values())

    def list_stale(self, status: FileStatus, older_than: float, limit: int = 100) -> list[FileRecord]:
        with self.lock:
            rows = sorted((v for v in self.versions.values()
                           if v.status == status and v.updated_at < older_than
                           and not self.heads[v.file_id]["deleted"]), key=lambda v: v.updated_at)
            return [self._view(v) for v in rows[:limit]]

    def versions_to_prune(self, limit: int = 500) -> list[FileRecord]:
        with self.lock:
            out = []
            for fid, head in self.heads.items():
                if head["deleted"]:
                    continue
                keep = self.tenants[head["tenant_id"]].keep_versions if head["tenant_id"] in self.tenants else 20
                old = sorted((v for (f, _), v in self.versions.items()
                              if f == fid and v.status == FileStatus.INDEXED
                              and v.version != head["current_version"]), key=lambda v: -v.version)
                out += [self._view(v) for v in old[keep:]]
            return out[:limit]

    # ---------------------------------------------------------------- outbox
    def fetch_outbox(self, limit: int = 100) -> list[OutboxMessage]:
        with self.lock:
            return [m for m in self.outbox if m.id not in self.sent][:limit]

    def relay_outbox(self, limit: int, send: Callable[[list[OutboxMessage]], None]) -> int:
        with self.lock:  # stands in for the row locks of the SQL version
            batch = [m for m in self.outbox if m.id not in self.sent][:limit]
            if not batch:
                return 0
            send(batch)  # raises -> nothing marked sent
            for m in batch:
                assert m.id is not None  # set by _push
                self.sent.add(m.id)
                self.sent_at[m.id] = time.time()
            return len(batch)

    def outbox_oldest_unsent_age(self) -> float:
        with self.lock:
            pending = [self.created_at.get(m.id, time.time()) for m in self.outbox if m.id not in self.sent]
        return max(0.0, time.time() - min(pending)) if pending else 0.0

    def purge_outbox(self, sent_before: float) -> int:
        with self.lock:
            old = {i for i, t in self.sent_at.items() if t < sent_before}
            self.outbox = [m for m in self.outbox if m.id not in old]
            for i in old:
                self.sent_at.pop(i)
            return len(old)

    def expire_idempotency_keys(self, created_before: float) -> int:
        n = 0
        with self.lock:
            for v in self.versions.values():
                if v.idempotency_key and v.created_at < created_before:
                    v.idempotency_key = None
                    n += 1
        return n

    # ---------------------------------------------------------------- tenants
    def get_tenant(self, tenant_id: str) -> Optional[Tenant]:
        with self.lock:
            t = self.tenants.get(tenant_id)
            return copy.deepcopy(t) if t else None

    def create_tenant(self, tenant: Tenant) -> None:
        with self.lock:
            self.tenants.setdefault(tenant.tenant_id, copy.deepcopy(tenant))

    def update_tenant(self, tenant_id: str, **fields) -> bool:
        _check_updatable("tenants", TENANT_UPDATABLE, fields)
        with self.lock:
            t = self.tenants.get(tenant_id)
            if not t or not fields:
                return False
            if "status" in fields:   # the enum, as Postgres reads it back; an unknown one changes nothing
                fields["status"] = TenantStatus(fields["status"])
            for k, v in fields.items():
                setattr(t, k, v)
            return True

    # ---------------------------------------------------------------- users
    def get_account(self, user_id: str) -> Optional[Account]:
        with self.lock:
            a = self.accounts.get(user_id)
            return copy.deepcopy(a) if a else None

    def get_accounts(self, user_ids: Sequence[str]) -> dict[str, Account]:
        with self.lock:
            return {u: copy.deepcopy(self.accounts[u]) for u in user_ids if u in self.accounts}

    def create_account(self, account: Account) -> None:
        with self.lock:
            if account.user_id in self.accounts:
                return
            if account.email is not None and any(a.tenant_id == account.tenant_id and a.email is not None
                                                 and a.email.lower() == account.email.lower()
                                                 for a in self.accounts.values()):
                account = copy.deepcopy(account)
                account.email = None  # mirrors the unique (tenant, email) index: keep the first
            self.accounts[account.user_id] = copy.deepcopy(account)

    def request_purge(self, user_id: str, now: float, outbox: Sequence[OutboxMessage]) -> bool:
        with self.lock:
            a = self.accounts.get(user_id)
            if not a:
                return False
            a.purge_requested_at = now
            for m in outbox:
                self._push(m)
            return True

    def update_account(self, user_id: str, **fields) -> bool:
        _check_updatable("users", ACCOUNT_UPDATABLE, fields)
        with self.lock:
            a = self.accounts.get(user_id)
            if not a or not fields:
                return False
            if "status" in fields:   # the enum, as Postgres reads it back; an unknown one changes nothing
                fields["status"] = AccountStatus(fields["status"])
            email = fields.get("email")
            if email is not None and any(o.user_id != user_id and o.tenant_id == a.tenant_id
                                         and o.email is not None and o.email.lower() == email.lower()
                                         for o in self.accounts.values()):
                raise Conflict("users: a unique value is already taken")  # unique (tenant, lower(email)), not NULL
            for k, v in fields.items():
                setattr(a, k, v)
            return True

    def find_account_by_email(self, tenant_id: str, email: str) -> Optional[Account]:
        with self.lock:
            for a in self.accounts.values():
                if a.tenant_id == tenant_id and a.email is not None and a.email.lower() == email.lower():
                    return copy.deepcopy(a)
        return None

    # ---------------------------------------------------------------- shares
    def add_share(self, share: Share, outbox: Sequence[OutboxMessage] = ()) -> str:
        with self.lock:
            head = self.heads.get(share.file_id)
            if head is None:
                return "unchanged"
            k = (share.file_id, share.user_id)
            existing = self.shares.get(k)
            if existing and existing.role == share.role:
                return "unchanged"
            result = "updated" if existing else "created"
            self.shares[k] = copy.deepcopy(share)
            if share.user_id not in head["acl"]:
                head["acl"] = sorted(head["acl"] + [share.user_id])
            for m in outbox:
                self._push(m)
            return result

    def remove_share(self, file_id: str, user_id: str, outbox: Sequence[OutboxMessage] = ()) -> bool:
        with self.lock:
            if self.shares.pop((file_id, user_id), None) is None:
                return False
            head = self.heads.get(file_id)
            if head:
                head["acl"] = [u for u in head["acl"] if u != user_id]
            for m in outbox:
                self._push(m)
            return True

    def list_shares(self, file_id: str) -> list[Share]:
        with self.lock:
            return sorted((copy.deepcopy(s) for (f, _), s in self.shares.items() if f == file_id),
                          key=lambda s: s.created_at)

    def share_role(self, file_id: str, user_id: str) -> Optional[str]:
        with self.lock:
            s = self.shares.get((file_id, user_id))
            return s.role if s else None

    def files_owned_by(self, owner_id: str) -> list[FileRecord]:
        with self.lock:
            return [self._view(self._head_latest(fid)) for fid, h in self.heads.items()
                    if h["owner_id"] == owner_id and not h["deleted"]]

    def visible_file_ids(self, tenant_id: str, user_id: str, file_ids: Sequence[str]) -> dict[str, int]:
        with self.lock:
            out = {}
            for fid in file_ids:
                h = self.heads.get(fid)
                if (h and not h["deleted"] and h["tenant_id"] == tenant_id and h["current_version"]
                        and (h["owner_id"] == user_id or (fid, user_id) in self.shares)):
                    out[fid] = h["current_version"]
            return out

    def share_roles(self, user_id: str, file_ids: Sequence[str]) -> dict[str, str]:
        with self.lock:
            return {f: self.shares[(f, user_id)].role for f in file_ids if (f, user_id) in self.shares}

    def list_files(self, tenant_id: str, user_id: str, *, scope: str = 'all',
                   statuses: Optional[Iterable[FileStatus]] = None, has_current: Optional[bool] = None,
                   q: Optional[str] = None, sort: str = 'updated',
                   after: Optional[tuple] = None, limit: int = 50) -> list[FileRecord]:
        q = (q or "").lower()
        with self.lock:
            rows = []
            for fid, h in self.heads.items():
                if h["deleted"] or h["tenant_id"] != tenant_id:
                    continue
                mine = h["owner_id"] == user_id
                shared = (fid, user_id) in self.shares
                if not ((scope == "mine" and mine) or (scope == "shared" and shared)
                        or (scope == "all" and (mine or shared))):
                    continue
                v = self._head_latest(fid)
                if statuses and v.status not in statuses:
                    continue
                if has_current is not None and (h["current_version"] is not None) != has_current:
                    continue
                if q and q not in v.filename.lower():
                    continue
                rows.append(v)
            if sort == "name":
                rows.sort(key=lambda v: (v.filename.lower(), v.file_id))
                if after:
                    rows = [v for v in rows if (v.filename.lower(), v.file_id) > tuple(after)]
            else:
                rows.sort(key=lambda v: (v.updated_at, v.file_id), reverse=True)
                if after:
                    rows = [v for v in rows if (v.updated_at, v.file_id) < (float(after[0]), after[1])]
            return [self._view(v) for v in rows[:limit]]

    def files_shared_with(self, user_id: str) -> list[str]:
        with self.lock:
            return sorted(f for (f, u) in self.shares if u == user_id)


# ------------------------------------------------------------------ messaging
class MemoryBus:
    """Publisher + topic log; MemoryConsumer reads from it with offsets."""

    def __init__(self) -> None:
        self.log: dict[str, list[tuple[str, dict]]] = {}
        self.flushes = 0
        self.group_offsets: dict[tuple[str, str], int] = {}   # (group, topic) -> committed: Kafka keeps them per group

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError(f"{type(self).__name__} is down")

    def publish(self, topic: str, key: str, value: dict) -> None:
        self.log.setdefault(topic, []).append((key, copy.deepcopy(value)))

    def flush(self) -> None:
        self.flushes += 1

    def messages(self, topic: str) -> list[dict]:
        return [v for _, v in self.log.get(topic, [])]


class MemoryConsumer:
    """One partition per topic. `hold` pauses a topic until a time (like the
    Kafka consumer pausing a partition), using `clock` (epoch seconds)."""

    def __init__(self, bus: MemoryBus, topics: Sequence[str], clock: Callable[[], float] = time.time,
                 group: Optional[str] = None):
        self.bus = bus
        self.topics = list(topics)
        self.group = group   # given: start where the group committed, like Kafka (else from the start)
        self.committed = {t: bus.group_offsets.get((group, t), 0) if group else 0 for t in self.topics}
        self.offsets = dict(self.committed)
        self.held: dict[str, float] = {}
        self.clock = clock

    def poll(self, timeout: float) -> Optional[Message]:
        now = self.clock()
        for t in self.topics:
            if self.held.get(t, 0.0) > now:
                continue
            self.held.pop(t, None)
            log = self.bus.log.get(t, [])
            if self.offsets[t] < len(log):
                key, value = log[self.offsets[t]]
                msg = Message(topic=t, key=key, value=copy.deepcopy(value), raw=self.offsets[t])
                self.offsets[t] += 1
                return msg
        return None

    def commit(self, msg: Message) -> None:
        self.committed[msg.topic] = msg.raw + 1
        if self.group:
            self.bus.group_offsets[(self.group, msg.topic)] = msg.raw + 1

    def hold(self, msg: Message, until: float) -> None:
        self.offsets[msg.topic] = msg.raw  # redeliver this message
        self.held[msg.topic] = until

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ scanning
class FakeScanner:
    """Flags the EICAR test string, like a real antivirus would."""

    def __init__(self) -> None:
        self.calls = 0

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError("scanner is down")

    def scan(self, chunks: Iterable[bytes]) -> ScanResult:
        self.calls += 1
        data = b"".join(chunks)
        if EICAR in data:
            return ScanResult(clean=False, signature="Eicar-Test-Signature")
        return ScanResult(clean=True)


class NullOcr:
    def ocr(self, data: bytes, mime: str, pages: Sequence[int], timeout_s: Optional[float] = None) -> dict[int, str]:
        return {}


# ------------------------------------------------------------------ search index
_TOKEN = re.compile(r"\w+", re.UNICODE)


def _visible(src: dict, filters: dict) -> bool:
    if src.get("tenant_id") != filters["tenant_id"]:
        return False
    p = filters["principal"]
    if not (src.get("owner_id") == p or p in src.get("acl", [])):
        return False
    if filters.get("mime") and src.get("mime") not in filters["mime"]:
        return False
    if filters.get("owner_id") and src.get("owner_id") != filters["owner_id"]:
        return False
    if filters.get("not_owner_id") and src.get("owner_id") == filters["not_owner_id"]:
        return False
    if filters.get("created_from") and src.get("created_at", "") < filters["created_from"]:
        return False
    if filters.get("created_to") and src.get("created_at", "") >= filters["created_to"]:
        return False
    return True


class MemorySearchIndex:
    def __init__(self, model: str = "hashing") -> None:
        self.docs: dict[str, dict] = {}
        self.model = model  # what its vectors came from (Elasticsearch: the index's _meta)

    def embedding_model(self) -> str:
        return self.model

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError(f"{type(self).__name__} is down")

    def bulk_index(self, docs: Sequence[dict]) -> None:
        for d in docs:
            d = dict(d)
            self.docs[d.pop("_id")] = d

    def set_acl(self, file_id: str, acl: Sequence[str]) -> None:
        for d in self.docs.values():
            if d["file_id"] == file_id:
                d["acl"] = list(acl)

    def delete_file(self, file_id: str, below_version: Optional[int] = None, version: Optional[int] = None) -> None:
        for _id, d in list(self.docs.items()):
            if d["file_id"] != file_id:
                continue
            if version is not None and d["version"] != version:
                continue
            if below_version is not None and d["version"] >= below_version:
                continue
            del self.docs[_id]

    def lexical(self, query: str, filters: dict, size: int) -> list[Hit]:
        terms = [t.lower() for t in _TOKEN.findall(query)]
        scored = []
        for _id, d in self.docs.items():
            if not _visible(d, filters):
                continue
            text = [t.lower() for t in _TOKEN.findall(d["text"])]
            name = [t.lower() for t in _TOKEN.findall(d.get("filename", ""))]
            score = sum(text.count(t) + 2 * name.count(t) for t in terms)
            if score > 0:
                src = {k: v for k, v in d.items() if k != "embedding"}
                scored.append(Hit(_id, float(score), src))
        scored.sort(key=lambda h: (-h.score, h.id))
        return scored[:size]

    def facets(self, query: str, filters: dict, size: int = 10,
               files_per_bucket: int = 200) -> dict[str, list[FacetBucket]]:
        files_by = {"mime": {}, "owner_id": {}}
        for hit in self.lexical(query, filters, size=10_000):
            for field in files_by:
                files_by[field].setdefault(hit.source.get(field), set()).add(hit.source["file_id"])
        return {field: [FacetBucket(v, len(ids), tuple(sorted(ids))[:files_per_bucket])
                        for v, ids in sorted(((v, ids) for v, ids in buckets.items() if v is not None),
                                             key=lambda t: (-len(t[1]), t[0]))[:size]]
                for field, buckets in files_by.items()}

    def knn(self, vector: Sequence[float], filters: dict, k: int) -> list[Hit]:
        def cos(a: Sequence[float], b: Sequence[float]) -> float:
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(x * x for x in b)) or 1.0
            return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)

        scored = [Hit(_id, cos(vector, d["embedding"]), {k2: v for k2, v in d.items() if k2 != "embedding"})
                  for _id, d in self.docs.items() if "embedding" in d and _visible(d, filters)]  # as ES
        scored.sort(key=lambda h: (-h.score, h.id))
        return scored[:k]


# ------------------------------------------------------------------ the identity broadcast
class MemoryInvalidations:
    """The identity broadcast within one process: the API processes of a test share one."""

    def __init__(self) -> None:
        self._handlers: list[Callable[[Optional[str], Optional[str]], None]] = []

    def publish(self, tenant_id: Optional[str], user_id: Optional[str]) -> None:
        for handler in list(self._handlers):
            handler(tenant_id, user_id)

    def subscribe(self, handler: Callable[[Optional[str], Optional[str]], None]) -> None:
        self._handlers.append(handler)


# ------------------------------------------------------------------ rate limiting
# same token-bucket math as adapters/redis.py, in-process (tests, single-process dev)
class MemoryRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        now = self.clock()
        with self.lock:
            tokens, ts = self.buckets.get(key, (float(limit.burst), now))
            tokens = min(limit.burst, tokens + max(0.0, now - ts) * limit.refill_per_s)
            if tokens >= cost:
                tokens -= cost
                self.buckets[key] = (tokens, now)
                return Decision(True, limit.burst, math.floor(tokens), 0.0)
            self.buckets[key] = (tokens, now)
            retry = math.ceil((cost - tokens) * 1000 / limit.refill_per_s) / 1000.0
            return Decision(False, limit.burst, math.floor(tokens), retry)


class NoRateLimiter:
    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        return Decision(True, limit.burst, limit.burst, 0.0)


class MemoryBillingProvider:
    """The billing provider for tests: keeps every report, ignores a repeated idempotency key (as providers do)."""
    def __init__(self) -> None:
        self.reports: list[dict] = []
        self.down = False

    def report(self, customer_id: str, period: str, meter: str, quantity: str, idempotency_key: str) -> None:
        if self.down:
            raise ConnectionError("billing provider is down")
        if any(r["idempotency_key"] == idempotency_key for r in self.reports):
            return
        self.reports.append({"customer_id": customer_id, "period": period, "meter": meter, "quantity": quantity,
                             "idempotency_key": idempotency_key})

