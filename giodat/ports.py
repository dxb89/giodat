"""Interfaces (ports) between services and infrastructure adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional, Protocol, Sequence

from .domain import Account, Adjustment, AuditEvent, ClosedPeriod, FileRecord, FileStatus, Share, Tenant

if TYPE_CHECKING:  # config value type, annotations only
    from .config import RateLimit

# The fields a repo update may set, the repository's contract: anything else is a ValueError, before
# the record is looked up. Counters and identity (used_bytes, status of a version, tenant_id, ...) move only through
# their own methods: the quota counter only inside transition/delete (invariant 6).
FILE_UPDATABLE = frozenset({"reason", "reason_code", "updated_at", "upload_id", "expires_at", "attempts"})
TENANT_UPDATABLE = frozenset({"name", "plan", "quota_bytes", "rate_multiplier", "status", "keep_versions",
                              "updated_at", "billing_customer_id"})
ACCOUNT_UPDATABLE = frozenset({"email", "display_name", "status", "last_seen_at", "purge_requested_at"})


@dataclass
class ObjectInfo:
    size: int
    etag: str = ""
    # full-object SHA-256 (hex) verified by the storage service itself, if it
    # supports checksums (S3 x-amz-checksum-sha256). None -> caller must hash.
    sha256: Optional[str] = None


class ObjectStore(Protocol):
    def presign_put(self, bucket: str, key: str, content_type: str, expires_s: int,
                    sha256: Optional[str] = None) -> tuple[str, dict]:
        """Returns (url, headers the client must send). With sha256 and a
        checksum-capable store, the store itself rejects mismatching bytes."""
        ...
    def presign_post(self, bucket: str, key: str, content_type: str, size: int, expires_s: int,
                     sha256: Optional[str] = None) -> dict:
        """Browser-form upload ({"url", "fields"}) whose signed policy pins the
        key, the Content-Type and the exact byte size: the store rejects
        anything else *before* storing it."""
        ...

    def presign_get(self, bucket: str, key: str, expires_s: int,
                    filename: Optional[str] = None, content_type: Optional[str] = None) -> str:
        """Download URL on the *download* origin, forcing Content-Disposition:
        attachment (and a safe Content-Type) via response overrides."""
        ...
    def create_multipart(self, bucket: str, key: str, content_type: str) -> str: ...
    def presign_part(self, bucket: str, key: str, upload_id: str, part_no: int, expires_s: int) -> str: ...
    def list_parts(self, bucket: str, key: str, upload_id: str) -> list[dict]: ...
    def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[dict]) -> None: ...
    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None: ...
    def list_multipart_uploads(self, bucket: str) -> Iterator[dict]:
        """In-progress multipart uploads: {"key", "upload_id", "initiated" (epoch s)}."""
        ...
    def list_objects(self, bucket: str) -> Iterator[dict]:
        """Every object in the bucket: {"key", "size", "modified" (epoch s)}, in key order."""
        ...
    def head(self, bucket: str, key: str) -> Optional[ObjectInfo]: ...
    def iter_bytes(self, bucket: str, key: str, chunk_size: int = 1 << 20) -> Iterator[bytes]: ...
    def get_bytes(self, bucket: str, key: str) -> bytes: ...
    def put_bytes(self, bucket: str, key: str, data: bytes, content_type: str) -> None: ...
    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None: ...
    def delete(self, bucket: str, key: str) -> None: ...


@dataclass
class OutboxMessage:
    topic: str
    key: str
    payload: dict
    id: Optional[int] = None


class FileRepo(Protocol):
    """Files and their versions. A file has one row of identity (owner,
    tenant, acl, current_version, next_version, deleted) and N version rows
    (bytes + pipeline status). Methods taking `version=None` mean the latest
    *allocated* version (possibly still processing)."""

    def create(self, rec: FileRecord) -> None:
        """New file with rec as version 1. Reserves rec.size on the tenant's
        used_bytes in the same transaction (raises QuotaExceeded). The tenant
        row must exist. Raises Conflict on duplicate idempotency key."""
        ...

    def create_version(self, rec: FileRecord, expected_latest: Optional[int] = None) -> FileRecord:
        """Allocate the next version number atomically and insert rec as that
        version (rec.version is ignored), reserving quota. With
        expected_latest, raises Conflict if another version was allocated
        meanwhile (optimistic concurrency, `If-Match`). Raises NotFound if the
        file is deleted. Returns the stored record."""
        ...

    def get(self, file_id: str, version: Optional[int] = None) -> Optional[FileRecord]: ...
    def get_latest_many(self, file_ids: Sequence[str]) -> dict[str, FileRecord]:
        """Latest version of each file that exists (deleted ones included), in one query."""
        ...
    def list_versions(self, file_id: str) -> list[FileRecord]:
        """Newest first."""
        ...
    def live_versions(self, keys: Sequence[tuple[str, str, int]]) -> set[tuple[str, str, int]]:
        """Which of these (tenant, file, version) are live versions (not ended): what storage may hold."""
        ...
    def find_by_idempotency(self, user_id: str, key: str) -> Optional[FileRecord]:
        """Scoped to the uploader (owner or editor)."""
        ...
    def find_dedupe(self, owner_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        """Newest live version with this name and these bytes whose upload has *finished* (not
        pending: a pending version may never receive its bytes) and that is its
        file's current version, or the file has none yet (still processing).
        Old versions don't count: search and download serve only the current one."""
        ...

    def find_pending_upload(self, user_id: str, sha256: str, filename: str) -> Optional[FileRecord]:
        """The caller's own unfinished upload of this exact file (version 1 of a
        new file, still pending), so re-adding it resumes instead of starting over."""
        ...
    def reserved_bytes(self, tenant_id: str) -> int: ...

    def transition(
        self,
        file_id: str,
        from_statuses: Iterable[FileStatus],
        to_status: FileStatus,
        outbox: Sequence[OutboxMessage] = (),
        version: Optional[int] = None,
        **fields,
    ) -> bool:
        """Atomically move one version's status if currently in from_statuses,
        updating `fields` and inserting outbox rows in the same transaction.
        - `attempts` resets to 0 when the status actually changes (unless given).
        - live -> dead releases the version's bytes from the tenant counter.
        - -> INDEXED advances files.current_version to max(current, version).
        - `fields` only from FILE_UPDATABLE (ValueError otherwise).
        Returns False (and changes nothing) if the precondition fails."""
        ...

    def delete_file(self, file_id: str, outbox: Sequence[OutboxMessage] = (), reason: str = "",
                    reason_code: str = "deleted") -> bool:
        """Mark the file deleted and every live version DELETED (releasing
        bytes), with outbox rows, atomically. False if already deleted."""
        ...

    def enqueue(self, outbox: Sequence[OutboxMessage]) -> None:
        """Insert outbox rows without a status change."""
        ...

    def list_indexed(self, after: Optional[str] = None, limit: int = 500) -> list[FileRecord]:
        """Every live file's current (searchable) version, by file_id (bytewise) after `after`:
        what the search index should hold. For rebuilding it (`reindex`)."""
        ...
    def progressed_past(self, status: FileStatus, since: float) -> bool:
        """Did any version move from `status` to a later pipeline stage after `since`? (Is that
        stage's worker getting through its queue, so a file waiting in `status` is queued, not lost?)"""
        ...
    def list_stale(self, status: FileStatus, older_than: float, limit: int = 100) -> list[FileRecord]:
        """Versions of non-deleted files stuck in `status`."""
        ...
    def versions_to_prune(self, limit: int = 500) -> list[FileRecord]:
        """Indexed, non-current versions beyond each tenant's keep_versions
        (newest kept), for live files."""
        ...
    def relay_outbox(self, limit: int, send: Callable[[list[OutboxMessage]], None]) -> int:
        """Lock up to `limit` unsent rows (SKIP LOCKED, so several relays can
        run), call send(rows) (publish + flush), then mark them sent, all in
        one transaction. If send raises, nothing is marked sent."""
        ...

    def fetch_outbox(self, limit: int = 100) -> list[OutboxMessage]: ...
    def purge_outbox(self, sent_before: float) -> int: ...
    def outbox_oldest_unsent_age(self) -> float: ...
    def expire_idempotency_keys(self, created_before: float) -> int: ...


class DirectoryRepo(Protocol):
    """Tenants, users and shares. Implemented by the same adapter as FileRepo
    (shares touch files.acl and the outbox in one transaction)."""

    def get_tenant(self, tenant_id: str) -> Optional[Tenant]: ...
    def create_tenant(self, tenant: Tenant) -> None:
        """Insert if absent (concurrent first logins must not fail)."""
        ...
    def update_tenant(self, tenant_id: str, audit: Sequence[AuditEvent] = (), /, **fields) -> bool:
        """Set `fields` (only from TENANT_UPDATABLE: ValueError otherwise), with `audit` in the same transaction.
        False: no such tenant, or no fields (nothing written)."""
        ...

    def get_account(self, user_id: str) -> Optional[Account]: ...
    def get_accounts(self, user_ids: Sequence[str]) -> dict[str, Account]: ...
    def create_account(self, account: Account) -> None:
        """Insert if absent."""
        ...
    def update_account(self, user_id: str, audit: Sequence[AuditEvent] = (), /, **fields) -> bool:
        """Set `fields` (only from ACCOUNT_UPDATABLE: ValueError otherwise; an email another user of the tenant has:
        Conflict), with `audit` in the same transaction. False: no such user, or no fields (nothing written)."""
        ...
    def request_purge(self, user_id: str, now: float, outbox: Sequence[OutboxMessage],
                      audit: Sequence[AuditEvent] = ()) -> bool:
        """Mark the user's purge as requested, queue its job and record `audit`, in one transaction (False: no such
        user)."""
        ...
    def find_account_by_email(self, tenant_id: str, email: str) -> Optional[Account]: ...

    def add_share(self, share: Share, outbox: Sequence[OutboxMessage] = (), audit: Sequence[AuditEvent] = ()) -> str:
        """Upsert a share (+ files.acl + outbox + audit, atomically). Returns
        "created", "updated" (role changed) or "unchanged" (nothing written)."""
        ...
    def remove_share(self, file_id: str, user_id: str, outbox: Sequence[OutboxMessage] = (),
                     audit: Sequence[AuditEvent] = ()) -> bool:
        """Delete a share (+ files.acl + outbox + audit, atomically); False: there was none (nothing written)."""
        ...
    def list_shares(self, file_id: str) -> list[Share]: ...
    def share_role(self, file_id: str, user_id: str) -> Optional[str]: ...
    def files_owned_by(self, owner_id: str) -> list[FileRecord]:
        """Latest version of every non-deleted file the user owns."""
        ...
    def visible_file_ids(self, tenant_id: str, user_id: str, file_ids: Sequence[str]) -> dict[str, int]:
        """{file_id: current_version} for files that are live, have an indexed
        current version, are in the tenant, and are owned by or shared with
        the user, according to Postgres (the source of truth)."""
        ...
    def files_shared_with(self, user_id: str) -> list[str]: ...
    def share_roles(self, user_id: str, file_ids: Sequence[str]) -> dict[str, str]: ...
    def list_files(self, tenant_id: str, user_id: str, *, scope: str = "all",
                   statuses: Optional[Iterable[FileStatus]] = None, has_current: Optional[bool] = None,
                   q: Optional[str] = None, sort: str = "updated", after: Optional[tuple] = None,
                   limit: int = 50) -> list[FileRecord]:
        """Latest version of live files the user owns (scope=mine), has been
        shared (shared) or either (all). statuses filters the latest version's
        status; has_current, whether the file has a current version.
        sort=updated: (updated_at, file_id) DESC, cursor `after` =
        (updated_at, file_id); sort=name: (lower(filename), file_id) ASC."""
        ...


class AdminRepo(Protocol):
    def list_accounts(self, tenant_id: str, *, status: Optional[str] = None, q: Optional[str] = None,
                      after: Optional[str] = None, limit: int = 50) -> list[Account]:
        """Ordered by user_id; `q` matches email / display name / id (case-insensitive substring)."""
        ...
    def list_tenants(self, *, q: Optional[str] = None, status: Optional[str] = None,
                     after: Optional[str] = None, limit: int = 50) -> list[Tenant]: ...
    def tenant_stats(self, tenant_id: str) -> dict:
        """{"files", "versions", "users_active", "users_deactivated", "storage_bytes"}"""
        ...
    def rollup_usage(self, day: date, snapshot: bool) -> int:
        """Upsert tenant_usage_daily for `day` (a date) for every tenant created before the day ended (earlier days
        count as zero). Counters: from the audit log. Snapshots: snapshot=True writes the live ones; otherwise a row
        keeps its own, and a new row gets the live counts and storage 0 (ADR 62). Returns the rows written."""
        ...
    def settle_storage(self, since: date, until: date) -> int:
        """Lower each row's storage_bytes in since..until (inclusive) to the bytes its tenant held at the day's end:
        versions whose bytes arrived before it and that hadn't ended by then. Never raises one, never adds a row
        (ADR 62).
        Returns the rows looked at."""
        ...
    def list_ai_tokens(self, tenant_id: str, since: str, until: str) -> dict[str, tuple[int, int]]:
        """Model -> (input, output) tokens over the days since..until (inclusive, 'YYYY-MM-DD'), as rolled up."""
        ...
    def list_seats(self, tenant_id: str, period: str) -> list[tuple[Optional[str], Optional[str]]]:
        """The users who acted in the billing period ('YYYY-MM'), as rolled up: (user_id, None), or (None, the day
        they were erased) for a purged user; ids sorted, erased ones last."""
        ...
    def list_usage(self, tenant_id: Optional[str], since: str, until: str) -> list:
        """UsageDay rows for since..until (inclusive ISO dates). tenant_id=None:
        one summed row per day across all tenants."""
        ...


class AuditRepo(Protocol):
    def add_audit(self, event: AuditEvent) -> None:
        """Write one event on its own. A change that must not commit without its event passes the event to the repo
        method making the change instead (its `audit` argument): one transaction."""
        ...
    def list_audit(self, tenant_id: str, *, before_id: Optional[int] = None, limit: int = 50,
                   file_id: Optional[str] = None, actor_id: Optional[str] = None,
                   action: Optional[str] = None, since: Optional[float] = None,
                   until: Optional[float] = None) -> list:
        """Newest first (by id), one tenant only."""
        ...
    def purge_audit(self, created_before: float) -> int: ...
    def ensure_audit_partitions(self) -> int:
        """Make sure this month and the coming ones have their audit partition; returns how many were made (0 where
        the store isn't partitioned)."""
        ...


class BillingRepo(Protocol):
    """Closed billing periods (ADR 53): written once by the close, never changed."""
    def tenant_ids_created_before(self, before: float) -> list[str]: ...
    def close_billing_period(self, closed: ClosedPeriod) -> bool:
        """Insert the frozen period, its tokens and seat list in one transaction; False if it was closed already."""
        ...
    def get_billing_period(self, tenant_id: str, period: str) -> Optional[ClosedPeriod]: ...
    def erase_seats(self, user_id: str, on: str, audit: Sequence[AuditEvent] = ()) -> int:
        """A purged user: every seat of theirs (open sets and closed lists) keeps only the day they were erased;
        `audit` in the same transaction (nothing written for an unknown user)."""
        ...
    def add_adjustment(self, adjustment: Adjustment, audit: Sequence[AuditEvent] = ()) -> None:
        """Record the adjustment and `audit` in one transaction."""
        ...
    def list_adjustments(self, tenant_id: str, period: str) -> list[Adjustment]: ...
    def unpushed_billing_periods(self) -> list[tuple[ClosedPeriod, Optional[str]]]:
        """Closed periods not yet pushed, oldest first, with their tenant's billing customer id (None: unlinked)."""
        ...
    def mark_billing_pushed(self, tenant_id: str, period: str, at: float) -> None: ...
    def list_billing_periods(self, tenant_id: Optional[str] = None, period: Optional[str] = None,
                             ) -> list[ClosedPeriod]:
        """Closed periods of one tenant (newest first) or of one period (by tenant), without their seat lists."""
        ...
    def purge_billing(self, closed_before: float) -> int:
        """Retention: closed periods (and their adjustments) older than this go; returns the periods removed."""
        ...


class BillingProvider(Protocol):
    """Where closed periods are billed (ADR 53): prices, invoices and payment are the provider's. One report
    per tenant, period and meter; `idempotency_key` makes a retried report a no-op there. Raises when not taken."""
    def report(self, customer_id: str, period: str, meter: str, quantity: str, idempotency_key: str) -> None: ...


class StageHealthRepo(Protocol):
    """Outage flags, one per pipeline stage: "a dependency of this stage is down since T"."""

    def mark_stage_down(self, stage: str, now: float, fresh_after: float) -> None:
        """Set or refresh the flag. A refresh keeps the start of the current outage; a flag last
        seen at or before `fresh_after` (stale, left behind) starts a new one at `now`."""
        ...

    def clear_stage_down(self, stage: str) -> None: ...

    def stage_down_since(self, stage: str, fresh_after: float) -> Optional[float]:
        """When the outage began, if the flag was refreshed after `fresh_after`; else None."""
        ...


class Repo(FileRepo, DirectoryRepo, AdminRepo, AuditRepo, StageHealthRepo, BillingRepo, Protocol):
    """Everything PostgresRepo implements, for services that use several parts."""


@dataclass
class Message:
    """One consumed message (the messaging port)."""
    topic: str
    key: Optional[str]
    value: Any  # a dict; anything else (e.g. text that wasn't JSON) is dead-lettered by the runner
    raw: Any = None  # adapter-specific handle used for commit


class Consumer(Protocol):
    def poll(self, timeout: float) -> Optional[Message]: ...
    def commit(self, msg: Message) -> None: ...
    def hold(self, msg: Message, until: float) -> None:
        """Don't consume `msg` yet: deliver it (and what follows on its
        partition) again once `until` (epoch seconds) has passed. Other
        partitions/topics keep flowing; nothing is committed."""
        ...
    def close(self) -> None: ...


class LLMUnavailable(Exception):
    """The LLM backend is down, overloaded or too slow (infrastructure, not a business rule)."""
    code = "llm_unavailable"


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLM(Protocol):
    name: str

    def answer(self, question: str, sources: Sequence[dict]) -> LLMResult: ...


@dataclass
class Decision:
    allowed: bool
    limit: int            # bucket capacity (burst)
    remaining: int        # whole tokens left after this request
    retry_after_s: float  # 0 when allowed


class RateLimiter(Protocol):
    """Token buckets (per_minute, burst, refill_per_s from config.RateLimit)."""
    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision: ...
    def ping(self, timeout: float) -> None: ...


class Invalidations(Protocol):
    """Tells every API process that an identity changed (a tenant, a user, or everyone when both are None), so their
    caches drop it at once. Best effort, at most once: the cache's TTL still bounds a lost message."""
    def publish(self, tenant_id: Optional[str], user_id: Optional[str]) -> None: ...
    def subscribe(self, handler: Callable[[Optional[str], Optional[str]], None]) -> None: ...


class Publisher(Protocol):
    def publish(self, topic: str, key: str, value: dict) -> None: ...
    def flush(self) -> None: ...


@dataclass
class ScanResult:
    clean: bool
    signature: Optional[str] = None
    too_large: bool = False  # the scanner refused the size (clamd StreamMaxLength): not scanned


class Scanner(Protocol):
    def scan(self, chunks: Iterable[bytes]) -> ScanResult: ...

    def ping(self, timeout: float) -> None:
        """Raises when the scanner doesn't answer (outage checks)."""
        ...


@dataclass
class ExtractResult:
    pages: list[str]
    metadata: dict = field(default_factory=dict)
    page_count: Optional[int] = None  # set (with no pages) when over max_pages: nothing was extracted


class Extractor(Protocol):
    def ping(self, timeout: float) -> None:
        """Raises when the extractor isn't there (outage checks)."""
        ...

    def extract(self, data: bytes, mime: str, max_pages: Optional[int] = None) -> ExtractResult:
        """Past `max_pages`, returns the count without extracting (a long PDF would run out the timeout)."""
        ...


class OcrEngine(Protocol):
    def ocr(self, data: bytes, mime: str, pages: Sequence[int], timeout_s: Optional[float] = None) -> dict[int, str]:
        """Raises PermanentError if this file can't be OCR'd (crash, timeout)."""
        ...


class Embedder(Protocol):
    dims: int
    model: str  # recorded with the index: vectors of different models can't be mixed

    def embed(self, texts: Sequence[str], kind: str = "document") -> list[list[float]]:
        """kind: "document" (chunks) or "query" (asymmetric models embed them differently)."""
        ...


@dataclass
class Hit:
    id: str
    score: float
    source: dict


@dataclass(frozen=True)
class FacetBucket:
    """One facet value among keyword matches. `file_ids` lets the caller recount
    after the Postgres access check; it holds at most `files_per_bucket` ids,
    so when it's full, `files` (distinct files in the index) is larger."""
    value: str
    files: int
    file_ids: tuple[str, ...]


class IndexAdmin(Protocol):
    """Index lifecycle for `reindex`: physical indexes behind the search alias."""
    def create_index(self, name: str, body: dict) -> bool:
        """False if it already exists (a re-run continues into it)."""
        ...
    def alias_indices(self) -> list[str]: ...
    def move_alias(self, to_index: str) -> list[str]:
        """Point the alias at `to_index` only (atomically); returns the indexes it left."""
        ...
    def count(self, index: str) -> int:
        """Documents in `index`, after a refresh."""
        ...


class SearchIndex(Protocol):
    def embedding_model(self) -> str:
        """The model the live index's vectors came from (its `_meta`); "hashing" if unrecorded."""
        ...
    def bulk_index(self, docs: Sequence[dict]) -> None: ...
    def delete_file(self, file_id: str, below_version: Optional[int] = None,
                    version: Optional[int] = None) -> None:
        """All chunks of a file; or only versions < below_version; or one version."""
        ...
    def set_acl(self, file_id: str, acl: Sequence[str]) -> None: ...
    def lexical(self, query: str, filters: dict, size: int) -> list[Hit]: ...
    def knn(self, vector: Sequence[float], filters: dict, k: int) -> list[Hit]: ...
    def facets(self, query: str, filters: dict, size: int = 10,
               files_per_bucket: int = 200) -> dict[str, list[FacetBucket]]:
        """Per mime / owner_id among keyword matches: distinct files + their ids."""
        ...
