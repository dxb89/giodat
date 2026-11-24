"""Postgres-backed repository (psycopg 3 + pool): files + versions, outbox,
tenants/users/shares, audit log. Schema: migrations/001..005."""
from __future__ import annotations

import json
import time
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, LiteralString, Optional, Sequence, cast, overload

from .. import metrics
from ..domain import (
    ACTION_COUNTERS,
    COUNTERS,
    DEAD,
    LLM_TOKENS_ACTION,
    PIPELINE,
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
from ..ports import ACCOUNT_UPDATABLE, FILE_UPDATABLE, TENANT_UPDATABLE, OutboxMessage

if TYPE_CHECKING:  # for annotations only
    from psycopg import Connection

_DEAD = [s.value for s in DEAD]
_NOT_HELD = [*_DEAD, FileStatus.PENDING.value]   # billed storage: dead, or reserved but no bytes yet (ADR 62)
# Ending a version that holds bytes: one without uploaded_at (from before migration 020, or verified by older code
# during the rollout) gets its old updated_at as its arrival, so the days it was kept stay billed. In an UPDATE the
# right side reads the row as it was before. ADR 62.
_ARRIVAL_OR_OLD_UPDATE: LiteralString = "COALESCE(uploaded_at, updated_at)"
# The daily usage rollup and the billing close's settling read every tenant: batch statements, given their own
# statement timeout in place of the requests' (DB_STATEMENT_TIMEOUT_MS, or the login role's behind PgBouncer). For
# this transaction only, so it is safe with PgBouncer's transaction pooling. They write only the usage tables.
_BATCH_TIMEOUT: LiteralString = "SET LOCAL statement_timeout = '120s'"

# (FileRecord field, SQL expression) for the version+file join
_FIELDS = (
    ("file_id", "v.file_id"), ("owner_id", "f.owner_id"), ("tenant_id", "f.tenant_id"),
    ("filename", "v.filename"), ("mime", "v.mime"), ("size", "v.size"), ("sha256", "v.sha256"),
    ("version", "v.version"), ("status", "v.status"), ("idempotency_key", "v.idempotency_key"),
    ("upload_id", "v.upload_id"), ("reason", "v.reason"), ("reason_code", "v.reason_code"),
    ("attempts", "v.attempts"),
    ("uploaded_by", "v.uploaded_by"), ("comment", "v.comment"), ("acl", "f.acl"),
    ("current_version", "f.current_version"), ("deleted", "(f.deleted_at IS NOT NULL)"),
    ("created_at", "v.created_at"), ("updated_at", "v.updated_at"), ("expires_at", "v.expires_at"),
)
_SELECT = (f"SELECT {', '.join(expr for _, expr in _FIELDS)} "
           "FROM file_versions v JOIN files f ON f.file_id = v.file_id")
_LATEST = "v.version = f.next_version - 1"
_VERSION_COLS = ("file_id", "version", "filename", "mime", "size", "sha256", "status", "idempotency_key",
                 "upload_id", "reason", "reason_code", "attempts", "uploaded_by", "comment", "created_at", "updated_at",
                 "expires_at")
_UPDATABLE = FILE_UPDATABLE   # the port's contract; also the allowlist for _q (security class 7)

_TENANT_COLS = ("tenant_id", "name", "plan", "quota_bytes", "rate_multiplier", "status",
                "used_bytes", "keep_versions", "created_at", "updated_at", "billing_customer_id")
_TENANT_UPDATABLE = TENANT_UPDATABLE
_ACCOUNT_COLS = ("user_id", "tenant_id", "email", "display_name", "status", "created_at", "last_seen_at",
                 "purge_requested_at")
_ACCOUNT_UPDATABLE = ACCOUNT_UPDATABLE


def _record(row: Sequence[Any]) -> FileRecord:
    d = dict(zip((name for name, _ in _FIELDS), row, strict=True))
    d["status"] = FileStatus(d["status"])
    d["acl"] = list(d["acl"] or [])
    return FileRecord(**d)


def _value(v: Any) -> Any:
    return v.value if hasattr(v, "value") else v



def _like(q: str) -> str:
    """A contains-pattern for ILIKE that matches `q` literally: its `\\`, `%` and `_` are escaped."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _q(sql: str) -> LiteralString:
    """SQL assembled from code constants and allowlisted column names only, never from input.
    psycopg's types require literal SQL to make injection visible: this marks the dynamic spots."""
    return cast(LiteralString, sql)

class PostgresRepo:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10,
                 pool_timeout_s: float = 5.0, statement_timeout_ms: int = 5000, read_dsn: Optional[str] = None):
        from psycopg import errors
        from psycopg_pool import ConnectionPool

        self._unique_violation = errors.UniqueViolation
        # kill slow queries; 0: not per connection (behind PgBouncer, which refuses `options`: the login role has it)
        kwargs = {"options": f"-c statement_timeout={statement_timeout_ms}"} if statement_timeout_ms else {}
        self.pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=True,
            timeout=pool_timeout_s,  # waiting for a free connection raises PoolTimeout
            kwargs=kwargs,
        )
        # reads that tolerate a replica's lag (the audit reader, usage, tenant stats): never one that re-reads a write
        self.read_pool = self.pool if not read_dsn else ConnectionPool(
            read_dsn, min_size=min_size, max_size=max_size, open=True, timeout=pool_timeout_s, kwargs=kwargs)

    def ping(self, timeout: float) -> None:
        """Readiness: can this instance get a connection and run a query?"""
        with self.pool.connection(timeout=timeout) as conn:
            conn.execute("SELECT 1").fetchone()

    def ping_read(self, timeout: float) -> None:
        """Readiness of DATABASE_READ_URL (the audit reader, usage, tenant stats): reported, not required."""
        with self.read_pool.connection(timeout=timeout) as conn:
            conn.execute("SELECT 1").fetchone()

    # ---------------------------------------------------------------- stage outages
    def mark_stage_down(self, stage: str, now: float, fresh_after: float) -> None:
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO stage_outages (stage, down_since, seen_at) VALUES (%s, %s, %s) "
                         "ON CONFLICT (stage) DO UPDATE SET seen_at = EXCLUDED.seen_at, down_since = CASE "
                         "WHEN stage_outages.seen_at > %s THEN stage_outages.down_since "
                         "ELSE EXCLUDED.down_since END", (stage, now, now, fresh_after))

    def clear_stage_down(self, stage: str) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM stage_outages WHERE stage = %s", (stage,))

    def stage_down_since(self, stage: str, fresh_after: float) -> Optional[float]:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT down_since FROM stage_outages WHERE stage = %s AND seen_at > %s",
                               (stage, fresh_after)).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        self.pool.close()
        if self.read_pool is not self.pool:
            self.read_pool.close()

    # ================================================================ files
    @overload
    def _fetch(self, where: str, params: Sequence, many: Literal[False] = False) -> Optional[FileRecord]: ...
    @overload
    def _fetch(self, where: str, params: Sequence, many: Literal[True]) -> list[FileRecord]: ...

    def _fetch(self, where: str, params: Sequence, many: bool = False) -> Optional[FileRecord] | list[FileRecord]:
        with self.pool.connection() as conn:
            cur = conn.execute(_q(f"{_SELECT} WHERE {where}"), params)
            if many:
                return [_record(r) for r in cur.fetchall()]
            row = cur.fetchone()
        return _record(row) if row else None

    @staticmethod
    def _insert_audit(conn: Connection, events: Sequence[AuditEvent]) -> None:
        for event in events:
            row = conn.execute(
                "INSERT INTO audit_events (tenant_id, actor_id, action, file_id, details, trace_id, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (event.tenant_id, event.actor_id, event.action, event.file_id,
                 json.dumps(event.details, default=str), event.trace_id, event.created_at)).fetchone()
            assert row is not None  # INSERT ... RETURNING: always one row
            event.id = row[0]

    @staticmethod
    def _insert_outbox(conn: Connection, outbox: Sequence[OutboxMessage]) -> None:
        for m in outbox:
            conn.execute("INSERT INTO outbox (topic, key, payload) VALUES (%s, %s, %s)",
                         (m.topic, m.key, json.dumps(stamp(m.payload))))

    @staticmethod
    def _reserve(conn: Connection, tenant_id: str, size: int) -> None:
        # one conditional UPDATE: atomic check-and-reserve, O(1); only the
        # tenant row is locked (until commit)
        if conn.execute("UPDATE tenants SET used_bytes = used_bytes + %s "
                        "WHERE tenant_id = %s AND used_bytes + %s <= quota_bytes RETURNING used_bytes",
                        (size, tenant_id, size)).fetchone() is None:
            if conn.execute("SELECT 1 FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone() is None:
                raise ValueError(f"tenant {tenant_id} does not exist")
            raise QuotaExceeded("tenant storage quota exceeded")

    @staticmethod
    def _release(conn: Connection, tenant_id: str, size: int) -> None:
        if size:
            conn.execute("UPDATE tenants SET used_bytes = GREATEST(0, used_bytes - %s) WHERE tenant_id = %s",
                         (size, tenant_id))

    @staticmethod
    def _insert_version(conn: Connection, rec: FileRecord, version: int) -> None:
        values = [getattr(rec, c) for c in _VERSION_COLS]
        values[_VERSION_COLS.index("version")] = version
        values[_VERSION_COLS.index("status")] = rec.status.value
        conn.execute(f"INSERT INTO file_versions ({', '.join(_VERSION_COLS)}) "
                     f"VALUES ({', '.join(['%s'] * len(_VERSION_COLS))})", values)

    def create(self, rec: FileRecord) -> None:
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    self._reserve(conn, rec.tenant_id, rec.size)
                    conn.execute("INSERT INTO files (file_id, owner_id, tenant_id, acl, created_at, "
                                 "current_version, next_version) VALUES (%s, %s, %s, '{}', %s, NULL, 2)",
                                 (rec.file_id, rec.owner_id, rec.tenant_id, rec.created_at))
                    self._insert_version(conn, rec, 1)
        except self._unique_violation as exc:
            raise Conflict("duplicate file or idempotency key") from exc

    def create_version(self, rec: FileRecord, expected_latest: Optional[int] = None) -> FileRecord:
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    head = conn.execute("SELECT next_version, deleted_at, owner_id, tenant_id FROM files "
                                        "WHERE file_id = %s FOR UPDATE", (rec.file_id,)).fetchone()
                    if head is None or head[1] is not None:
                        raise NotFound("file not found")
                    version, tenant_id = head[0], head[3]
                    if expected_latest is not None and expected_latest != version - 1:
                        raise Conflict(f"file changed: latest version is {version - 1}")
                    self._reserve(conn, tenant_id, rec.size)
                    conn.execute("UPDATE files SET next_version = next_version + 1 WHERE file_id = %s",
                                 (rec.file_id,))
                    self._insert_version(conn, rec, version)
        except self._unique_violation as exc:
            raise Conflict("duplicate idempotency key") from exc
        created = self.get(rec.file_id, version)
        assert created is not None  # committed just above
        return created

    def get(self, file_id: str, version: Optional[int] = None) -> Optional[FileRecord]:
        if version is None:
            return self._fetch(f"v.file_id = %s AND {_LATEST}", (file_id,))
        return self._fetch("v.file_id = %s AND v.version = %s", (file_id, version))

    def get_latest_many(self, file_ids: Sequence[str]) -> dict[str, FileRecord]:
        if not file_ids:
            return {}
        return {r.file_id: r for r in self._fetch(f"v.file_id = ANY(%s) AND {_LATEST}", (list(file_ids),), many=True)}

    def live_versions(self, keys: Sequence[tuple[str, str, int]]) -> set[tuple[str, str, int]]:
        if not keys:
            return set()
        with self.pool.connection() as conn:   # the primary: the sweep deletes on this answer
            rows = conn.execute(
                "SELECT f.tenant_id, v.file_id, v.version FROM file_versions v JOIN files f ON f.file_id = v.file_id "
                "JOIN unnest(%s::text[], %s::text[], %s::int[]) AS k(tenant_id, file_id, version) "
                "ON k.file_id = v.file_id AND k.version = v.version AND k.tenant_id = f.tenant_id "
                "WHERE v.status <> ALL(%s)",
                ([k[0] for k in keys], [k[1] for k in keys], [k[2] for k in keys], _DEAD)).fetchall()
        return {(r[0], r[1], int(r[2])) for r in rows}

    def list_versions(self, file_id: str) -> list[FileRecord]:
        return self._fetch("v.file_id = %s ORDER BY v.version DESC", (file_id,), many=True)

    def find_by_idempotency(self, user_id: str, key: str) -> Optional[FileRecord]:
        return self._fetch("v.uploaded_by = %s AND v.idempotency_key = %s", (user_id, key))

    def find_dedupe(self, owner_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        return self._fetch("f.owner_id = %s AND v.sha256 = %s AND v.filename = %s "
                           "AND v.status <> ALL(%s) AND v.status <> 'pending' "
                           "AND (f.current_version IS NULL OR v.version = f.current_version) "
                           "AND f.deleted_at IS NULL ORDER BY v.created_at DESC LIMIT 1",
                           (owner_id, sha256, filename, _DEAD))

    def find_pending_upload(self, user_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        return self._fetch("v.version = 1 AND v.uploaded_by = %s AND v.sha256 = %s AND v.filename = %s "
                           "AND v.status = 'pending' AND f.deleted_at IS NULL "
                           "ORDER BY v.created_at DESC LIMIT 1", (user_id, sha256, filename))

    def reserved_bytes(self, tenant_id: str) -> int:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT used_bytes FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()
        return int(row[0]) if row else 0

    def transition(self, file_id: str, from_statuses: Iterable[FileStatus], to_status: FileStatus,
                   outbox: Sequence[OutboxMessage] = (), version: Optional[int] = None, **fields) -> bool:
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"cannot update fields: {unknown}")
        allowed = {s.value for s in from_statuses}
        fields.setdefault("updated_at", time.time())
        with self.pool.connection() as conn:
            with conn.transaction():
                version_sql = "%s" if version is not None else \
                    "(SELECT next_version - 1 FROM files WHERE file_id = %s)"
                row = conn.execute(
                    "SELECT v.version, v.status, f.tenant_id, v.size FROM file_versions v "
                    "JOIN files f ON f.file_id = v.file_id "
                    f"WHERE v.file_id = %s AND v.version = {version_sql} FOR UPDATE OF v",
                    (file_id, version if version is not None else file_id)).fetchone()
                if row is None or row[1] not in allowed:
                    return False
                ver, old_status, tenant_id, size = row[0], FileStatus(row[1]), row[2], row[3]
                if old_status != to_status and "attempts" not in fields:
                    fields["attempts"] = 0
                if old_status != to_status:  # same-status updates (re-sends) don't move it
                    fields["status_changed_at"] = fields["updated_at"]
                if old_status == FileStatus.PENDING and to_status not in DEAD and to_status != old_status:
                    fields["uploaded_at"] = fields["updated_at"]   # its bytes are in storage (ADR 62)
                if old_status not in DEAD and to_status in DEAD:
                    fields["ended_at"] = fields["updated_at"]      # held until now (ADR 62)
                sets = ", ".join(["status = %s"] + [f"{k} = %s" for k in fields])
                if old_status not in DEAD and old_status != FileStatus.PENDING and to_status in DEAD:
                    sets += ", uploaded_at = " + _ARRIVAL_OR_OLD_UPDATE
                conn.execute(_q(f"UPDATE file_versions SET {sets} WHERE file_id = %s AND version = %s"),
                             [to_status.value, *fields.values(), file_id, ver])
                if old_status not in DEAD and to_status in DEAD:
                    self._release(conn, tenant_id, size)
                if to_status == FileStatus.INDEXED:
                    # search switches to this version atomically; never moves backwards
                    conn.execute("UPDATE files SET current_version = GREATEST(COALESCE(current_version, 0), %s) "
                                 "WHERE file_id = %s", (ver, file_id))
                self._insert_outbox(conn, outbox)
        metrics.FILE_TRANSITIONS.inc(to=to_status.value)
        return True

    def delete_file(self, file_id: str, outbox: Sequence[OutboxMessage] = (), reason: str = '',
                    reason_code: str = 'deleted') -> bool:
        now = time.time()
        with self.pool.connection() as conn:
            with conn.transaction():
                head = conn.execute("UPDATE files SET deleted_at = %s WHERE file_id = %s AND deleted_at IS NULL "
                                    "RETURNING tenant_id", (now, file_id)).fetchone()
                if head is None:
                    return False
                live = conn.execute("SELECT COALESCE(SUM(size), 0) FROM file_versions "
                                    "WHERE file_id = %s AND status <> ALL(%s)", (file_id, _DEAD)).fetchone()
                assert live is not None  # an aggregate: always one row
                self._release(conn, head[0], int(live[0]))
                conn.execute("UPDATE file_versions SET status = 'deleted', updated_at = %s, reason_code = %s, "
                             "reason = COALESCE(NULLIF(%s, ''), reason), "
                             "ended_at = CASE WHEN status <> ALL(%s) THEN %s ELSE ended_at END, "
                             "uploaded_at = CASE WHEN status <> ALL(%s) THEN " + _ARRIVAL_OR_OLD_UPDATE +
                             " ELSE uploaded_at END "
                             "WHERE file_id = %s AND status <> 'deleted'",
                             (now, reason_code, reason, _DEAD, now, _NOT_HELD, file_id))
                self._insert_outbox(conn, outbox)
        metrics.FILE_TRANSITIONS.inc(to=FileStatus.DELETED.value)
        return True

    def enqueue(self, outbox: Sequence[OutboxMessage]) -> None:
        if not outbox:
            return
        with self.pool.connection() as conn:
            with conn.transaction():
                self._insert_outbox(conn, outbox)

    def list_indexed(self, after: Optional[str] = None, limit: int = 500) -> list[FileRecord]:
        # COLLATE "C": bytewise, the order Python's str comparison uses (callers compare ids as str)
        return self._fetch('v.version = f.current_version AND f.deleted_at IS NULL '
                           'AND v.file_id COLLATE "C" > %s ORDER BY v.file_id COLLATE "C" LIMIT %s',
                           (after or "", limit), many=True)

    def progressed_past(self, status: FileStatus, since: float) -> bool:
        later = [s.value for s in PIPELINE[PIPELINE.index(status) + 1:]]
        # a status *change* after `since` (a re-send's same-status bump isn't one); older rows fall back
        # to updated_at. file_versions_status_changed: an index probe per status
        with self.pool.connection() as conn:
            row = conn.execute("SELECT EXISTS (SELECT 1 FROM file_versions WHERE status = ANY(%s) "
                               "AND COALESCE(status_changed_at, updated_at) > %s)", (later, since)).fetchone()
        return bool(row and row[0])

    def list_stale(self, status: FileStatus, older_than: float, limit: int = 100) -> list[FileRecord]:
        return self._fetch("v.status = %s AND v.updated_at < %s AND f.deleted_at IS NULL "
                           "ORDER BY v.updated_at LIMIT %s", (status.value, older_than, limit), many=True)

    def versions_to_prune(self, limit: int = 500) -> list[FileRecord]:
        return self._fetch(
            "(v.file_id, v.version) IN (SELECT file_id, version FROM ("
            "  SELECT v.file_id, v.version, t.keep_versions,"
            "         row_number() OVER (PARTITION BY v.file_id ORDER BY v.version DESC) AS rn"
            "  FROM file_versions v JOIN files f ON f.file_id = v.file_id"
            "  JOIN tenants t ON t.tenant_id = f.tenant_id"
            "  WHERE v.status = 'indexed' AND f.deleted_at IS NULL"
            "    AND v.version IS DISTINCT FROM f.current_version"
            ") ranked WHERE rn > keep_versions LIMIT %s)", (limit,), many=True)

    # ================================================================ outbox
    def relay_outbox(self, limit: int, send: Callable[[list[OutboxMessage]], None]) -> int:
        with self.pool.connection() as conn:
            with conn.transaction():
                rows = conn.execute(
                    "SELECT id, topic, key, payload FROM outbox WHERE sent_at IS NULL "
                    "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (limit,)).fetchall()
                if not rows:
                    return 0
                batch = [OutboxMessage(topic=t, key=k, payload=p if isinstance(p, dict) else json.loads(p), id=i)
                         for i, t, k, p in rows]
                send(batch)  # publish + flush; an exception rolls back, rows stay unsent
                conn.execute("UPDATE outbox SET sent_at = now() WHERE id = ANY(%s)", ([m.id for m in batch],))
        return len(batch)

    def fetch_outbox(self, limit: int = 100) -> list[OutboxMessage]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, topic, key, payload FROM outbox WHERE sent_at IS NULL ORDER BY id LIMIT %s",
                (limit,)).fetchall()
        return [OutboxMessage(topic=t, key=k, payload=p if isinstance(p, dict) else json.loads(p), id=i)
                for i, t, k, p in rows]

    def outbox_oldest_unsent_age(self) -> float:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT EXTRACT(EPOCH FROM now() - MIN(created_at)) FROM outbox "
                               "WHERE sent_at IS NULL").fetchone()
        return float(row[0] or 0.0) if row else 0.0

    # Purges delete in batches, one transaction each: a backlog (e.g. AUDIT_RETENTION_S lowered from
    # 400 to 90 days) would otherwise be one DELETE that hits DB_STATEMENT_TIMEOUT_MS every run, forever.
    PURGE_BATCH = 10_000

    def _purge(self, table: LiteralString, where: LiteralString, param: object) -> int:
        total = 0
        while True:
            with self.pool.connection() as conn:
                n = conn.execute(f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE {where} LIMIT %s)",
                                 (param, self.PURGE_BATCH)).rowcount
            total += n
            if n < self.PURGE_BATCH:
                return total

    def purge_outbox(self, sent_before: float) -> int:
        return self._purge("outbox", "sent_at < to_timestamp(%s)", sent_before)

    def expire_idempotency_keys(self, created_before: float) -> int:
        # in batches, as _purge: after a backlog one UPDATE would pass the statement timeout and fail every run
        total = 0
        while True:
            with self.pool.connection() as conn:
                n = conn.execute(
                    "UPDATE file_versions SET idempotency_key = NULL WHERE (file_id, version) IN "
                    "(SELECT file_id, version FROM file_versions WHERE idempotency_key IS NOT NULL AND created_at < %s "
                    "LIMIT %s)", (created_before, self.PURGE_BATCH)).rowcount
            total += n
            if n < self.PURGE_BATCH:
                return total

    # ================================================================ tenants
    def get_tenant(self, tenant_id: str) -> Optional[Tenant]:
        with self.pool.connection() as conn:
            row = conn.execute(f"SELECT {', '.join(_TENANT_COLS)} FROM tenants WHERE tenant_id = %s",
                               (tenant_id,)).fetchone()
        if not row:
            return None
        d = dict(zip(_TENANT_COLS, row, strict=True))
        d["status"] = TenantStatus(d["status"])
        return Tenant(**d)

    def create_tenant(self, tenant: Tenant) -> None:
        values = [_value(getattr(tenant, c)) for c in _TENANT_COLS]
        with self.pool.connection() as conn:
            conn.execute(f"INSERT INTO tenants ({', '.join(_TENANT_COLS)}) VALUES "
                         f"({', '.join(['%s'] * len(_TENANT_COLS))}) ON CONFLICT (tenant_id) DO NOTHING", values)

    def update_tenant(self, tenant_id: str, audit: Sequence[AuditEvent] = (), /, **fields) -> bool:
        return self._update("tenants", "tenant_id", tenant_id, _TENANT_UPDATABLE, fields, audit)

    # ================================================================ users
    def _account(self, row: Sequence[Any]) -> Account:
        d = dict(zip(_ACCOUNT_COLS, row, strict=True))
        d["status"] = AccountStatus(d["status"])
        return Account(**d)

    def get_account(self, user_id: str) -> Optional[Account]:
        return self.get_accounts([user_id]).get(user_id)

    def get_accounts(self, user_ids: Sequence[str]) -> dict[str, Account]:
        if not user_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(f"SELECT {', '.join(_ACCOUNT_COLS)} FROM users WHERE user_id = ANY(%s)",
                                (list(user_ids),)).fetchall()
        return {r[0]: self._account(r) for r in rows}

    def create_account(self, account: Account) -> None:
        values = [_value(getattr(account, c)) for c in _ACCOUNT_COLS]
        sql = (f"INSERT INTO users ({', '.join(_ACCOUNT_COLS)}) VALUES "
               f"({', '.join(['%s'] * len(_ACCOUNT_COLS))}) ON CONFLICT DO NOTHING")
        with self.pool.connection() as conn:
            # ON CONFLICT DO NOTHING also covers a duplicate (tenant, email); in
            # that case retry without the email so the user can still sign in
            cur = conn.execute(sql, values)
            if cur.rowcount == 0 and account.email is not None:   # "" too: the index covers every non-NULL value
                if conn.execute("SELECT 1 FROM users WHERE user_id = %s", (account.user_id,)).fetchone() is None:
                    values[_ACCOUNT_COLS.index("email")] = None
                    conn.execute(sql, values)

    def update_account(self, user_id: str, audit: Sequence[AuditEvent] = (), /, **fields) -> bool:
        return self._update("users", "user_id", user_id, _ACCOUNT_UPDATABLE, fields, audit)

    def request_purge(self, user_id: str, now: float, outbox: Sequence[OutboxMessage],
                      audit: Sequence[AuditEvent] = ()) -> bool:
        with self.pool.connection() as conn:
            with conn.transaction():
                n = conn.execute("UPDATE users SET purge_requested_at = %s WHERE user_id = %s",
                                 (now, user_id)).rowcount
                if n:
                    self._insert_outbox(conn, outbox)
                    self._insert_audit(conn, audit)
        return bool(n)

    def find_account_by_email(self, tenant_id: str, email: str) -> Optional[Account]:
        with self.pool.connection() as conn:
            row = conn.execute(f"SELECT {', '.join(_ACCOUNT_COLS)} FROM users "
                               "WHERE tenant_id = %s AND lower(email) = lower(%s)", (tenant_id, email)).fetchone()
        return self._account(row) if row else None

    def _update(self, table: str, key_col: str, key: str, allowed: frozenset[str] | set[str],
                fields: dict[str, Any], audit: Sequence[AuditEvent] = ()) -> bool:
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot update {table} fields: {unknown}")
        if not fields:
            return False
        sets = ", ".join(f"{k} = %s" for k in fields)
        try:
            with self.pool.connection() as conn, conn.transaction():
                cur = conn.execute(_q(f"UPDATE {table} SET {sets} WHERE {key_col} = %s"),
                                   [_value(v) for v in fields.values()] + [key])
                if cur.rowcount == 1:
                    self._insert_audit(conn, audit)
        except self._unique_violation as exc:
            raise Conflict(f"{table}: a unique value is already taken") from exc
        return cur.rowcount == 1

    # ================================================================ shares
    def add_share(self, share: Share, outbox: Sequence[OutboxMessage] = (), audit: Sequence[AuditEvent] = ()) -> str:
        with self.pool.connection() as conn:
            with conn.transaction():
                row = conn.execute(
                    "INSERT INTO file_shares (file_id, user_id, granted_by, created_at, role) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (file_id, user_id) DO UPDATE "
                    "SET role = EXCLUDED.role, granted_by = EXCLUDED.granted_by "
                    "WHERE file_shares.role <> EXCLUDED.role RETURNING (xmax = 0) AS inserted",
                    (share.file_id, share.user_id, share.granted_by, share.created_at, share.role)).fetchone()
                if row is None:
                    return "unchanged"
                conn.execute("UPDATE files SET acl = (SELECT ARRAY(SELECT DISTINCT unnest(acl || %s::text) "
                             "ORDER BY 1)) WHERE file_id = %s", (share.user_id, share.file_id))
                self._insert_outbox(conn, outbox)
                self._insert_audit(conn, audit)
        return "created" if row[0] else "updated"

    def remove_share(self, file_id: str, user_id: str, outbox: Sequence[OutboxMessage] = (),
                     audit: Sequence[AuditEvent] = ()) -> bool:
        with self.pool.connection() as conn:
            with conn.transaction():
                cur = conn.execute("DELETE FROM file_shares WHERE file_id = %s AND user_id = %s",
                                   (file_id, user_id))
                if cur.rowcount == 0:
                    return False
                conn.execute("UPDATE files SET acl = array_remove(acl, %s) WHERE file_id = %s", (user_id, file_id))
                self._insert_outbox(conn, outbox)
                self._insert_audit(conn, audit)
        return True

    def list_shares(self, file_id: str) -> list[Share]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT file_id, user_id, granted_by, created_at, role FROM file_shares "
                                "WHERE file_id = %s ORDER BY created_at", (file_id,)).fetchall()
        return [Share(*r) for r in rows]

    def share_role(self, file_id: str, user_id: str) -> Optional[str]:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT role FROM file_shares WHERE file_id = %s AND user_id = %s",
                               (file_id, user_id)).fetchone()
        return row[0] if row else None

    def files_owned_by(self, owner_id: str) -> list[FileRecord]:
        return self._fetch(f"f.owner_id = %s AND f.deleted_at IS NULL AND {_LATEST}", (owner_id,), many=True)

    def visible_file_ids(self, tenant_id: str, user_id: str, file_ids: Sequence[str]) -> dict[str, int]:
        if not file_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT f.file_id, f.current_version FROM files f WHERE f.file_id = ANY(%s) AND f.tenant_id = %s "
                "AND f.deleted_at IS NULL AND f.current_version IS NOT NULL AND (f.owner_id = %s OR EXISTS ("
                "  SELECT 1 FROM file_shares s WHERE s.file_id = f.file_id AND s.user_id = %s))",
                (list(file_ids), tenant_id, user_id, user_id)).fetchall()
        return {r[0]: r[1] for r in rows}

    def share_roles(self, user_id: str, file_ids: Sequence[str]) -> dict[str, str]:
        if not file_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT file_id, role FROM file_shares WHERE user_id = %s AND file_id = ANY(%s)",
                                (user_id, list(file_ids))).fetchall()
        return {r[0]: r[1] for r in rows}

    def list_files(self, tenant_id: str, user_id: str, *, scope: str = 'all',
                   statuses: Optional[Iterable[FileStatus]] = None, has_current: Optional[bool] = None,
                   q: Optional[str] = None, sort: str = 'updated',
                   after: Optional[tuple] = None, limit: int = 50) -> list[FileRecord]:
        shared = "EXISTS (SELECT 1 FROM file_shares s WHERE s.file_id = f.file_id AND s.user_id = %s)"
        where = [_LATEST, "f.tenant_id = %s", "f.deleted_at IS NULL"]
        params: list = [tenant_id]
        if scope == "mine":
            where.append("f.owner_id = %s")
            params.append(user_id)
        elif scope == "shared":
            where.append(shared)
            params.append(user_id)
        else:
            where.append(f"(f.owner_id = %s OR {shared})")
            params += [user_id, user_id]
        if statuses:
            where.append("v.status = ANY(%s)")
            params.append([st.value for st in statuses])
        if has_current is not None:
            where.append("f.current_version IS NOT NULL" if has_current else "f.current_version IS NULL")
        if q:
            where.append("v.filename ILIKE %s")
            params.append(_like(q))
        if sort == "name":
            if after:
                where.append("(lower(v.filename), v.file_id) > (%s, %s)")
                params += [after[0], after[1]]
            order = "lower(v.filename), v.file_id"
        else:
            if after:
                where.append("(v.updated_at, v.file_id) < (%s, %s)")
                params += [float(after[0]), after[1]]
            order = "v.updated_at DESC, v.file_id DESC"
        return self._fetch(f"{' AND '.join(where)} ORDER BY {order} LIMIT %s", params + [limit], many=True)

    def files_shared_with(self, user_id: str) -> list[str]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT file_id FROM file_shares WHERE user_id = %s ORDER BY file_id",
                                (user_id,)).fetchall()
        return [r[0] for r in rows]

    # ================================================================ admin queries
    def list_accounts(self, tenant_id: str, *, status: Optional[str] = None, q: Optional[str] = None,
                      after: Optional[str] = None, limit: int = 50) -> list[Account]:
        where, params = ["tenant_id = %s"], [tenant_id]
        if status:
            where.append("status = %s")
            params.append(status)
        if after:
            where.append("user_id > %s")
            params.append(after)
        if q:
            where.append("(email ILIKE %s OR display_name ILIKE %s OR user_id ILIKE %s)")
            like = _like(q)
            params += [like, like, like]
        with self.pool.connection() as conn:
            rows = conn.execute(_q(f"SELECT {', '.join(_ACCOUNT_COLS)} FROM users WHERE {' AND '.join(where)} "
                                   "ORDER BY user_id LIMIT %s"), params + [limit]).fetchall()
        return [self._account(r) for r in rows]

    def list_tenants(self, *, q: Optional[str] = None, status: Optional[str] = None, after: Optional[str] = None,
                     limit: int = 50) -> list[Tenant]:
        where, params = ["TRUE"], []
        if status:
            where.append("status = %s")
            params.append(status)
        if after:
            where.append("tenant_id > %s")
            params.append(after)
        if q:
            where.append("(tenant_id ILIKE %s OR name ILIKE %s)")
            like = _like(q)
            params += [like, like]
        with self.pool.connection() as conn:
            rows = conn.execute(_q(f"SELECT {', '.join(_TENANT_COLS)} FROM tenants WHERE {' AND '.join(where)} "
                                   "ORDER BY tenant_id LIMIT %s"), params + [limit]).fetchall()
        out = []
        for row in rows:
            d = dict(zip(_TENANT_COLS, row, strict=True))
            d["status"] = TenantStatus(d["status"])
            out.append(Tenant(**d))
        return out

    # A tenant's live files and versions and its active users: the dashboard's stats and the usage snapshot count them
    # the same way (one rule for "live"). _LIVE_JOINS goes after the outer query's `tenants t` and needs the `dead`
    # parameter (_DEAD); _LIVE_COUNTS selects from it. Grouped once for all tenants, not one count per tenant: the
    # rollup counts every tenant (one per-tenant count was 9 s at 5,000 tenants and 3M versions); a query for one
    # tenant still reads only its rows (the tenant's condition reaches the groups).
    _LIVE_JOINS: LiteralString = """
        LEFT JOIN (SELECT tenant_id, count(*) AS n FROM files WHERE deleted_at IS NULL GROUP BY tenant_id) live_files
          ON live_files.tenant_id = t.tenant_id
        LEFT JOIN (SELECT f.tenant_id, count(*) AS n FROM file_versions v JOIN files f ON f.file_id = v.file_id
                   WHERE f.deleted_at IS NULL AND v.status <> ALL(%(dead)s) GROUP BY f.tenant_id) live_versions
          ON live_versions.tenant_id = t.tenant_id
        LEFT JOIN (SELECT tenant_id, count(*) AS n FROM users WHERE status = 'active' GROUP BY tenant_id)
          active_users ON active_users.tenant_id = t.tenant_id"""
    _LIVE_COUNTS: LiteralString = """
          COALESCE(live_files.n, 0), COALESCE(live_versions.n, 0), COALESCE(active_users.n, 0)"""

    _STATS_SQL: LiteralString = "SELECT" + _LIVE_COUNTS + """,
          (SELECT count(*) FROM users u WHERE u.tenant_id = t.tenant_id AND u.status = 'deactivated'),
          t.used_bytes
        FROM tenants t""" + _LIVE_JOINS + " WHERE t.tenant_id = %(tenant_id)s"

    def tenant_stats(self, tenant_id: str) -> dict:
        with self.read_pool.connection() as conn:
            row = conn.execute(self._STATS_SQL, {"dead": _DEAD, "tenant_id": tenant_id}).fetchone()
        keys = ("files", "versions", "users_active", "users_deactivated", "storage_bytes")
        return dict(zip(keys, (int(x) for x in row), strict=True)) if row else dict.fromkeys(keys, 0)

    # Counters from the audit log (which actions count: domain.ACTION_COUNTERS, passed in). Snapshots: a snapshot
    # run writes the live ones; a re-roll keeps a row's own, and a row it creates (no run that day) gets storage 0,
    # which is billed, and the live counts, which aren't (ADR 62: never an estimate that could overbill;
    # settle_storage lowers the rows that have a snapshot). Only tenants that existed before the day ended get a row
    # (ADR 53). The counter columns are domain.COUNTERS written out (a new one: here too; the rule's test fails until
    # it is).
    _ROLLUP_SQL: LiteralString = """
        WITH counts AS (
          SELECT tenant_id,
            count(*) FILTER (WHERE action = ANY(%(uploads)s))   AS uploads,
            count(*) FILTER (WHERE action = ANY(%(downloads)s)) AS downloads,
            count(*) FILTER (WHERE action = ANY(%(searches)s))  AS searches,
            count(*) FILTER (WHERE action = ANY(%(asks)s))      AS asks,
            COALESCE(sum((details->>'tokens')::bigint) FILTER (WHERE action = %(llm_action)s), 0) AS llm_tokens
          FROM audit_events WHERE created_at >= %(start)s AND created_at < %(end)s GROUP BY tenant_id)
        INSERT INTO tenant_usage_daily (tenant_id, day, uploads, downloads, searches, asks, llm_tokens,
                                        storage_bytes, files, versions, users)
        SELECT t.tenant_id, %(day)s::date,
          COALESCE(c.uploads, 0), COALESCE(c.downloads, 0), COALESCE(c.searches, 0), COALESCE(c.asks, 0),
          COALESCE(c.llm_tokens, 0),
          CASE WHEN %(snapshot)s THEN t.used_bytes ELSE 0 END,""" + _LIVE_COUNTS + """
        FROM tenants t LEFT JOIN counts c ON c.tenant_id = t.tenant_id""" + _LIVE_JOINS + """
        WHERE t.created_at < %(end)s
        ON CONFLICT (tenant_id, day) DO UPDATE SET
          uploads = EXCLUDED.uploads, downloads = EXCLUDED.downloads, searches = EXCLUDED.searches,
          asks = EXCLUDED.asks, llm_tokens = EXCLUDED.llm_tokens,
          storage_bytes = CASE WHEN %(snapshot)s THEN EXCLUDED.storage_bytes ELSE tenant_usage_daily.storage_bytes END,
          files = CASE WHEN %(snapshot)s THEN EXCLUDED.files ELSE tenant_usage_daily.files END,
          versions = CASE WHEN %(snapshot)s THEN EXCLUDED.versions ELSE tenant_usage_daily.versions END,
          users = CASE WHEN %(snapshot)s THEN EXCLUDED.users ELSE tenant_usage_daily.users END"""

    def rollup_usage(self, day: date, snapshot: bool) -> int:
        start, end = day_bounds(day)
        actions = {c: [a for a, k in ACTION_COUNTERS.items() if k == c] for c in COUNTERS if c != "llm_tokens"}
        params = {**actions, "llm_action": LLM_TOKENS_ACTION, "start": start, "end": end, "day": day.isoformat(),
                  "dead": _DEAD, "snapshot": snapshot}
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(_BATCH_TIMEOUT)
            cur = conn.execute(self._ROLLUP_SQL, params)
            n = cur.rowcount
            # billing's AI meters: tokens per model, input and output apart, recounted for the day (idempotent)
            conn.execute("DELETE FROM tenant_usage_tokens WHERE day = %s", (day,))
            conn.execute(
                "INSERT INTO tenant_usage_tokens (tenant_id, day, model, input_tokens, output_tokens) "
                "SELECT tenant_id, %s, details->>'model', sum((details->>'input_tokens')::bigint), "
                "sum((details->>'output_tokens')::bigint) FROM audit_events "
                "WHERE action = %s AND details ? 'model' AND created_at >= %s AND created_at < %s "
                "GROUP BY tenant_id, details->>'model'", (day, LLM_TOKENS_ACTION, start, end))
            # seats: the tenant's own users who acted (never `system` or an operator acting in it); a purged user by
            # their erased seat (migration 019), never their id again: even if reactivated (their old audit rows
            # would bring the id back), so a purge is for good as far as billing goes
            conn.execute(
                "INSERT INTO tenant_seats (tenant_id, period, user_id, erased_on) "
                "SELECT DISTINCT a.tenant_id, %s, coalesce(u.erased_seat, a.actor_id), u.seats_erased_on "
                "FROM audit_events a JOIN users u ON u.user_id = a.actor_id AND u.tenant_id = a.tenant_id "
                # a purge without an erased seat (still running, or finished before 019 made 018's placeholders):
                # never by id
                "AND (u.erased_seat IS NOT NULL OR u.purge_requested_at IS NULL) "
                "WHERE a.created_at >= %s AND a.created_at < %s ON CONFLICT DO NOTHING",
                (day.strftime("%Y-%m"), start, end))
        return n

    # Lowers each row of the days to what the tenant held at the day's end, never raises it (ADR 62): the hourly
    # snapshot can hold bytes deleted after it, and reservations whose bytes never came. Held: a version whose bytes
    # arrived before the day ended (uploaded_at; older live rows: updated_at, never earlier than the arrival) and
    # that hadn't ended by then (ended_at; a dead version without one never counts). Rows only: a day without one
    # stays without.
    # One pass over the versions for all the days (the close settles a month): each adds its size from its arrival's
    # UTC day and takes it off from its end's (never before its arrival's), a day holds the running sum, and what came
    # before the first day is folded into it. Days are numbered since 1970-01-01; floor(x) / 86400 is exact, so
    # "arrived before the day's end" and "ended at or after it" hold to the last fraction of a second (a conversion
    # to a date or numeric could round a time just before midnight up to it).
    # shortcut: reads every version at each call (about 4 s at 3M versions); a per-tenant daily total kept as
    # versions arrive and end is the upgrade past that.
    _SETTLE_SQL: LiteralString = """
        WITH bounds AS (
          SELECT %(since)s::date - date '1970-01-01' AS first_day,
                 %(until)s::date - date '1970-01-01' AS last_day),
        held_versions AS (    -- each with the day its bytes arrived and the day it ended (dead only)
          SELECT * FROM (
            SELECT f.tenant_id, v.size,
              floor(COALESCE(v.uploaded_at, CASE WHEN v.status <> ALL(%(not_held)s) THEN v.updated_at END))::bigint
                / 86400 AS arrived,
              CASE WHEN v.status = ANY(%(dead)s) THEN floor(v.ended_at)::bigint / 86400 END AS ended
            FROM file_versions v JOIN files f ON f.file_id = v.file_id
            WHERE v.status <> ALL(%(dead)s) OR v.ended_at IS NOT NULL) versions
          WHERE arrived IS NOT NULL),
        deltas AS (
          SELECT tenant_id, GREATEST(arrived, first_day) AS day, size AS bytes FROM held_versions, bounds
          WHERE arrived <= last_day
          UNION ALL
          SELECT tenant_id, GREATEST(ended, arrived, first_day), -size FROM held_versions, bounds
          WHERE ended IS NOT NULL AND GREATEST(ended, arrived) <= last_day
          UNION ALL
          SELECT tenant_id, day - date '1970-01-01', 0 FROM tenant_usage_daily
          WHERE day >= %(since)s AND day <= %(until)s),    -- the usage rows by date: the index on day serves it
        held AS (
          SELECT tenant_id, day, sum(sum(bytes)) OVER (PARTITION BY tenant_id ORDER BY day) AS bytes
          FROM deltas GROUP BY tenant_id, day)
        UPDATE tenant_usage_daily t SET storage_bytes = LEAST(t.storage_bytes, h.bytes)
        FROM held h WHERE h.tenant_id = t.tenant_id AND h.day = t.day - date '1970-01-01'
          AND t.day >= %(since)s AND t.day <= %(until)s"""

    def settle_storage(self, since: date, until: date) -> int:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(_BATCH_TIMEOUT)
            return conn.execute(self._SETTLE_SQL, {"not_held": _NOT_HELD, "dead": _DEAD, "since": since,
                                                   "until": until}).rowcount

    # ================================================================ billing
    def tenant_ids_created_before(self, before: float) -> list[str]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT tenant_id FROM tenants WHERE created_at < %s ORDER BY tenant_id",
                                (before,)).fetchall()
        return [r[0] for r in rows]

    def close_billing_period(self, closed: ClosedPeriod) -> bool:
        with self.pool.connection() as conn, conn.transaction():
            n = conn.execute(
                "INSERT INTO billing_periods (tenant_id, period, closed_at, seats, storage_gb_months) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (closed.tenant_id, closed.period, closed.closed_at, closed.seats, closed.storage_gb_months)).rowcount
            if not n:
                return False      # closed already (a concurrent close): leave what's frozen alone
            for model, (i, o) in closed.ai_tokens.items():
                conn.execute("INSERT INTO billing_period_tokens (tenant_id, period, model, input_tokens, "
                             "output_tokens) VALUES (%s, %s, %s, %s, %s)",
                             (closed.tenant_id, closed.period, model, i, o))
            for user_id, erased_on in zip(closed.seat_list, closed.seat_erased_on, strict=True):
                conn.execute("INSERT INTO billing_period_seats (tenant_id, period, user_id, erased_on) "
                             "VALUES (%s, %s, %s, %s)", (closed.tenant_id, closed.period, user_id, erased_on))
        return True

    def get_billing_period(self, tenant_id: str, period: str) -> Optional[ClosedPeriod]:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT closed_at, seats, storage_gb_months, pushed_at FROM billing_periods "
                               "WHERE tenant_id = %s AND period = %s", (tenant_id, period)).fetchone()
            if row is None:
                return None
            tokens = conn.execute("SELECT model, input_tokens, output_tokens FROM billing_period_tokens "
                                  "WHERE tenant_id = %s AND period = %s", (tenant_id, period)).fetchall()
            seats = conn.execute("SELECT user_id, erased_on FROM billing_period_seats WHERE tenant_id = %s "
                                 "AND period = %s ORDER BY id", (tenant_id, period)).fetchall()
        return ClosedPeriod(tenant_id=tenant_id, period=period, closed_at=row[0], seats=row[1],
                            storage_gb_months=row[2], ai_tokens={m: (int(i), int(o)) for m, i, o in tokens},
                            seat_list=[s[0] for s in seats],
                            seat_erased_on=[s[1].isoformat() if s[1] else None for s in seats], pushed_at=row[3])

    def list_ai_tokens(self, tenant_id: str, since: str, until: str) -> dict[str, tuple[int, int]]:
        with self.read_pool.connection() as conn:
            rows = conn.execute("SELECT model, sum(input_tokens), sum(output_tokens) FROM tenant_usage_tokens "
                                "WHERE tenant_id = %s AND day BETWEEN %s AND %s GROUP BY model",
                                (tenant_id, since, until)).fetchall()
        return {r[0]: (int(r[1]), int(r[2])) for r in rows}

    def list_seats(self, tenant_id: str, period: str) -> list[tuple[Optional[str], Optional[str]]]:
        with self.read_pool.connection() as conn:
            rows = conn.execute("SELECT user_id, erased_on FROM tenant_seats WHERE tenant_id = %s AND period = %s "
                                "ORDER BY erased_on NULLS FIRST, user_id", (tenant_id, period)).fetchall()
        return [(None, r[1].isoformat()) if r[1] else (r[0], None) for r in rows]

    def erase_seats(self, user_id: str, on: str, audit: Sequence[AuditEvent] = ()) -> int:
        with self.pool.connection() as conn, conn.transaction():
            row = conn.execute("UPDATE users SET erased_seat = coalesce(erased_seat, 'erased-' || gen_random_uuid()), "
                               "seats_erased_on = coalesce(seats_erased_on, %s) WHERE user_id = %s "
                               "RETURNING erased_seat, seats_erased_on", (on, user_id)).fetchone()
            if row is None:
                return 0
            n = conn.execute("WITH gone AS (DELETE FROM tenant_seats WHERE user_id = %s RETURNING tenant_id, period) "
                             "INSERT INTO tenant_seats (tenant_id, period, user_id, erased_on) "
                             "SELECT tenant_id, period, %s, %s FROM gone ON CONFLICT DO NOTHING",
                             (user_id, row[0], row[1])).rowcount
            n += conn.execute("UPDATE billing_period_seats SET user_id = NULL, erased_on = %s WHERE user_id = %s",
                              (row[1], user_id)).rowcount
            self._insert_audit(conn, audit)
        return n

    def add_adjustment(self, adjustment: Adjustment, audit: Sequence[AuditEvent] = ()) -> None:
        a = adjustment
        with self.pool.connection() as conn, conn.transaction():
            self._insert_audit(conn, audit)
            conn.execute("INSERT INTO billing_adjustments (tenant_id, period, meter, amount, reason, actor_id, "
                         "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (a.tenant_id, a.period, a.meter, a.amount, a.reason, a.actor_id, a.created_at))

    def list_adjustments(self, tenant_id: str, period: str) -> list[Adjustment]:
        with self.read_pool.connection() as conn:
            rows = conn.execute("SELECT meter, amount, reason, actor_id, created_at FROM billing_adjustments "
                                "WHERE tenant_id = %s AND period = %s ORDER BY id", (tenant_id, period)).fetchall()
        return [Adjustment(tenant_id=tenant_id, period=period, meter=r[0], amount=r[1], reason=r[2], actor_id=r[3],
                           created_at=r[4]) for r in rows]

    def unpushed_billing_periods(self) -> list[tuple[ClosedPeriod, Optional[str]]]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT p.tenant_id, p.period, t.billing_customer_id FROM billing_periods p "
                                "LEFT JOIN tenants t USING (tenant_id) WHERE p.pushed_at IS NULL "
                                "ORDER BY p.closed_at, p.tenant_id").fetchall()
        out = []
        for tenant_id, period, customer in rows:
            p = self.get_billing_period(tenant_id, period)
            if p is not None:
                out.append((p, customer))
        return out

    def list_billing_periods(self, tenant_id: Optional[str] = None, period: Optional[str] = None,
                             ) -> list[ClosedPeriod]:
        where, params = [], list[object]()
        for clause, value in (("tenant_id = %s", tenant_id), ("period = %s", period)):
            if value is not None:
                where.append(clause)
                params.append(value)
        order = "tenant_id, period" if period is not None else "period DESC"
        with self.read_pool.connection() as conn:
            rows = conn.execute(_q("SELECT tenant_id, period, closed_at, seats, storage_gb_months, pushed_at "
                                   f"FROM billing_periods WHERE {' AND '.join(where) or 'true'} ORDER BY {order}"),
                                params).fetchall()
            tokens = conn.execute(_q("SELECT tenant_id, period, model, input_tokens, output_tokens "
                                     f"FROM billing_period_tokens WHERE {' AND '.join(where) or 'true'}"),
                                  params).fetchall()
        by: dict[tuple[str, str], dict[str, tuple[int, int]]] = {}
        for t, p, m, i, o in tokens:
            by.setdefault((t, p), {})[m] = (int(i), int(o))
        return [ClosedPeriod(tenant_id=r[0], period=r[1], closed_at=r[2], seats=r[3], storage_gb_months=r[4],
                             ai_tokens=by.get((r[0], r[1]), {}), seat_list=[], pushed_at=r[5]) for r in rows]

    def mark_billing_pushed(self, tenant_id: str, period: str, at: float) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE billing_periods SET pushed_at = %s WHERE tenant_id = %s AND period = %s "
                         "AND pushed_at IS NULL", (at, tenant_id, period))

    def purge_billing(self, closed_before: float) -> int:
        with self.pool.connection() as conn, conn.transaction():
            gone = conn.execute("DELETE FROM billing_periods WHERE closed_at < %s RETURNING tenant_id, period",
                                (closed_before,)).fetchall()
            for tenant_id, period in gone:
                for table in ("billing_period_tokens", "billing_period_seats", "billing_adjustments"):
                    conn.execute(_q(f"DELETE FROM {table} WHERE tenant_id = %s AND period = %s"), (tenant_id, period))
        return len(gone)

    def list_usage(self, tenant_id: Optional[str], since: str, until: str) -> list:
        cols = COUNTERS + SNAPSHOTS
        with self.read_pool.connection() as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    f"SELECT day::text, {', '.join(cols)} FROM tenant_usage_daily "
                    "WHERE tenant_id = %s AND day BETWEEN %s AND %s ORDER BY day",
                    (tenant_id, since, until)).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT day::text, {', '.join(f'sum({c})::bigint' for c in cols)} FROM tenant_usage_daily "
                    "WHERE day BETWEEN %s AND %s GROUP BY day ORDER BY day", (since, until)).fetchall()
        return [UsageDay(tenant_id=tenant_id or "*", day=r[0],
                         **{c: int(v or 0) for c, v in zip(cols, r[1:], strict=True)})
                for r in rows]

    # ================================================================ audit
    def add_audit(self, event: AuditEvent) -> None:
        with self.pool.connection() as conn:
            self._insert_audit(conn, [event])

    def list_audit(self, tenant_id: str, *, before_id: Optional[int] = None, limit: int = 50,
                   file_id: Optional[str] = None, actor_id: Optional[str] = None, action: Optional[str] = None,
                   since: Optional[float] = None, until: Optional[float] = None) -> list:
        where, params = ["tenant_id = %s"], list[object]([tenant_id])
        for clause, value in (("id < %s", before_id), ("file_id = %s", file_id), ("actor_id = %s", actor_id),
                              ("action = %s", action), ("created_at >= %s", since), ("created_at < %s", until)):
            if value is not None:
                where.append(clause)
                params.append(value)
        with self.read_pool.connection() as conn:
            rows = conn.execute(_q(
                "SELECT id, tenant_id, actor_id, action, file_id, details, trace_id, created_at FROM audit_events "
                f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s"), params + [limit]).fetchall()
        return [AuditEvent(id=r[0], tenant_id=r[1], actor_id=r[2], action=r[3], file_id=r[4],
                           details=r[5] if isinstance(r[5], dict) else json.loads(r[5] or "{}"),
                           trace_id=r[6], created_at=r[7]) for r in rows]

    # how many months ahead have their audit partition (migration 013): a missed run or two never sends rows to DEFAULT
    AUDIT_MONTHS_AHEAD = 2

    def purge_audit(self, created_before: float) -> int:
        # only through the owner's functions, which refuse a cutoff younger than the retention floor (migration 023):
        # whole months past the cutoff are dropped (no row-by-row DELETE, no bloat), the rest goes in batches
        from psycopg import errors
        try:
            with self.pool.connection() as conn:
                row = conn.execute("SELECT audit_partitions_drop_before(%s)", (created_before,)).fetchone()
            total = int(row[0] if row else 0)
            while True:
                with self.pool.connection() as conn:
                    one = conn.execute("SELECT audit_purge_before(%s, %s)",
                                       (created_before, self.PURGE_BATCH)).fetchone()
                n = int(one[0] if one else 0)
                total += n
                if n < self.PURGE_BATCH:
                    return total
        except errors.InsufficientPrivilege as exc:
            raise ValueError(str(exc).splitlines()[0]) from exc

    def ensure_audit_partitions(self) -> int:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT audit_partitions_ensure(%s)", (self.AUDIT_MONTHS_AHEAD,)).fetchone()
        return int(row[0]) if row else 0
