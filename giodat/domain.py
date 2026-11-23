"""Domain model, validation rules and pure helpers. No I/O in this module."""
from __future__ import annotations

import base64
import io
import json
import re
import time
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Callable, Optional, TypeVar


class FileStatus(str, Enum):
    PENDING = "pending"
    UPLOADED = "uploaded"
    SCANNED = "scanned"
    EXTRACTED = "extracted"
    INDEXED = "indexed"
    REJECTED = "rejected"
    FAILED = "failed"
    EXPIRED = "expired"
    DELETED = "deleted"


# the stages a file moves through after its upload completes, in order
PIPELINE = (FileStatus.UPLOADED, FileStatus.SCANNED, FileStatus.EXTRACTED, FileStatus.INDEXED)

# statuses whose bytes no longer count against the tenant's quota
DEAD = frozenset({FileStatus.REJECTED, FileStatus.FAILED, FileStatus.EXPIRED, FileStatus.DELETED})
# a pipeline stage, and the status its input files wait in
STAGE_INPUT = {"scan": FileStatus.UPLOADED, "extract": FileStatus.SCANNED, "index": FileStatus.EXTRACTED}
STAGE_OF = {status: stage for stage, status in STAGE_INPUT.items()}


def is_delayed(rec: "FileRecord", now: float, stuck_after_s: float) -> bool:
    """Waiting in the pipeline longer than usual (an outage or a long queue): users see "taking
    longer than usual". Pending isn't the pipeline (the user is still sending). Counted from the
    upload's start (the reconciler resets `updated_at` on every re-send), so an upload that itself
    took longer than `stuck_after_s` (a resumed one) shows it as soon as it completes."""
    return rec.status in STAGE_OF and now - rec.created_at > stuck_after_s

TERMINAL = {FileStatus.INDEXED, FileStatus.REJECTED, FileStatus.FAILED,
            FileStatus.EXPIRED, FileStatus.DELETED}

MIME_PDF = "application/pdf"
MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TEXT = "text/plain"
MIME_MARKDOWN = "text/markdown"

ALLOWED_TYPES: dict[str, set[str]] = {
    MIME_PDF: {".pdf"},
    MIME_DOCX: {".docx"},
    MIME_TEXT: {".txt"},
    MIME_MARKDOWN: {".md", ".markdown"},
}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_KEY_RE = re.compile(r"^(?P<tenant>[A-Za-z0-9_-]+)/(?P<file_id>[0-9a-f]{32})/v(?P<version>\d+)$")


# ---------------------------------------------------------------- errors
class DomainError(Exception):
    """A business rule said no. `code` is the stable machine-readable reason; how it's
    presented (e.g. the HTTP status) is up to the caller (api.py: HTTP_STATUS)."""
    code = "error"

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        if code:
            self.code = code


class ValidationError(DomainError):
    code = "invalid_request"


T = TypeVar("T")


def encode_cursor(data: dict) -> str:
    """Opaque page cursor (base64url JSON). Clients pass it back unchanged."""
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode()


def decode_cursor(cursor: Optional[str], read: Callable[[dict], T]) -> Optional[T]:
    """None without a cursor; otherwise `read` takes the fields out of it. Malformed
    input, or `read` raising ValueError/KeyError/TypeError, is a 400 "invalid cursor"."""
    if not cursor:
        return None
    try:
        return read(json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))))
    except (ValueError, KeyError, TypeError):
        raise ValidationError("invalid cursor") from None


class NotFound(DomainError):
    code = "not_found"


class Conflict(DomainError):
    code = "conflict"


class QuotaExceeded(DomainError):
    code = "quota_exceeded"


class Forbidden(DomainError):
    code = "forbidden"


class PermanentError(Exception):
    """Processing can never succeed for this input: mark failed, do not retry."""


# ---------------------------------------------------------------- model
@dataclass
class User:
    """The authenticated principal for one request (from the JWT)."""
    user_id: str
    tenant_id: str
    email: Optional[str] = None
    name: str = ""
    roles: tuple[str, ...] = ()


class TenantStatus(str, Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class AccountStatus(str, Enum):
    ACTIVE = "active"
    DEACTIVATED = "deactivated"


@dataclass
class Tenant:
    tenant_id: str
    quota_bytes: int
    name: str = ""
    plan: str = "free"
    rate_multiplier: float = 1.0
    status: TenantStatus = TenantStatus.ACTIVE
    used_bytes: int = 0  # live (non-dead) version bytes incl. pending reservations
    keep_versions: int = 20  # retention: newest N non-current versions are kept
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    billing_customer_id: Optional[str] = None  # the tenant at the billing provider; None: metered, never pushed


@dataclass
class Account:
    """Local mirror of an IdP user (row in `users`)."""
    user_id: str
    tenant_id: str
    email: Optional[str] = None
    display_name: str = ""
    status: AccountStatus = AccountStatus.ACTIVE
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    purge_requested_at: Optional[float] = None  # set with the purge job (request_purge): the deleter's proof


@dataclass
class Share:
    file_id: str
    user_id: str
    granted_by: str
    created_at: float = field(default_factory=time.time)
    role: str = "viewer"  # "viewer" | "editor"


@dataclass
class FileRecord:
    """One *version* of a file, plus the file-level fields it belongs to.

    Storage: `files` (identity: owner, tenant, acl, current/next version,
    deleted) + `file_versions` (everything per upload: bytes, status,
    pipeline state). Every version has its own object key and chunks.
    """
    file_id: str
    owner_id: str
    tenant_id: str
    filename: str
    mime: str
    size: int
    sha256: str
    version: int = 1
    status: FileStatus = FileStatus.PENDING
    idempotency_key: Optional[str] = None
    upload_id: Optional[str] = None  # multipart upload id
    reason: Optional[str] = None  # human-readable detail (English, for logs/admins)
    reason_code: Optional[str] = None  # machine-readable; see ReasonCode (UIs translate these)
    attempts: int = 0  # reconciler re-kicks in the current status (reset on every status change)
    uploaded_by: str = ""  # owner, or an editor for later versions
    comment: str = ""
    acl: list[str] = field(default_factory=list)  # file-level
    current_version: Optional[int] = None  # file-level: newest indexed version
    deleted: bool = False  # file-level
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.uploaded_by:
            self.uploaded_by = self.owner_id

    @property
    def object_key(self) -> str:
        return build_object_key(self.tenant_id, self.file_id, self.version)

    @property
    def artifact_key(self) -> str:
        return f"artifacts/{self.object_key}/chunks.json"

    @property
    def is_current(self) -> bool:
        return self.current_version == self.version

    def copy(self, **changes) -> "FileRecord":
        return replace(self, **changes)

    def public(self) -> dict:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "mime": self.mime,
            "size": self.size,
            "version": self.version,
            "current_version": self.current_version,
            "status": FileStatus.DELETED.value if self.deleted else self.status.value,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "uploaded_by": self.uploaded_by,
            "comment": self.comment,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def version_public(self) -> dict:
        return {
            "version": self.version, "status": self.status.value, "current": self.is_current,
            "filename": self.filename, "mime": self.mime, "size": self.size, "sha256": self.sha256,
            "uploaded_by": self.uploaded_by, "comment": self.comment, "reason": self.reason,
            "reason_code": self.reason_code,
            "created_at": self.created_at,
        }


class ReasonCode:
    """Stable, machine-readable reasons a version was rejected/failed/removed."""
    MALWARE = "malware"
    TYPE_MISMATCH = "type_mismatch"
    SIZE_MISMATCH = "size_mismatch"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    TOO_LARGE = "too_large"
    ARCHIVE_REJECTED = "archive_rejected"  # zip bomb, encrypted, corrupt DOCX container
    PART_SIZES = "part_sizes"
    EXTRACTION_FAILED = "extraction_failed"  # corrupt, password-protected, parser crash/timeout
    TOO_MANY_PAGES = "too_many_pages"
    NO_TEXT = "no_text"
    EXPIRED = "expired"  # upload never completed
    CANCELED = "canceled"
    STUCK = "stuck"  # pipeline gave up after retries
    RESTORE_FAILED = "restore_failed"  # copying the restored version's content failed
    PRUNED = "pruned"  # retention policy
    DELETED = "deleted"

    ALL = frozenset({MALWARE, TYPE_MISMATCH, SIZE_MISMATCH, CHECKSUM_MISMATCH, TOO_LARGE, ARCHIVE_REJECTED,
                     PART_SIZES, EXTRACTION_FAILED, TOO_MANY_PAGES, NO_TEXT, EXPIRED, CANCELED, STUCK,
                     RESTORE_FAILED, PRUNED, DELETED})


class Role(str, Enum):
    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"

    @property
    def can_write(self) -> bool:
        return self in (Role.OWNER, Role.EDITOR)


@dataclass
class InitRequest:
    filename: str
    size: int
    mime: str
    sha256: str
    comment: str = ""

    @classmethod
    def from_json(cls, body: dict) -> "InitRequest":
        if not isinstance(body, dict):
            raise ValidationError("body must be a JSON object")
        try:
            return cls(
                filename=str(body["filename"]),
                size=int(body["size"]),
                mime=str(body["mime"]).lower().strip(),
                sha256=str(body["sha256"]).lower().strip(),
                comment=str(body.get("comment") or "")[:500],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError(f"missing or invalid field: {exc}") from exc


@dataclass
class Chunk:
    chunk_no: int
    page: int
    text: str


# ---------------------------------------------------------------- helpers
def new_file_id() -> str:
    return uuid.uuid4().hex


def build_object_key(tenant_id: str, file_id: str, version: int) -> str:
    return f"{tenant_id}/{file_id}/v{version}"


def parse_object_key(key: str) -> tuple[str, str, int]:
    """Inverse of build_object_key. Raises ValidationError on foreign keys."""
    m = _KEY_RE.fullmatch(key)
    if not m:
        raise ValidationError(f"unrecognised object key: {key!r}")
    return m["tenant"], m["file_id"], int(m["version"])


def sanitize_filename(name: str, max_len: int = 200) -> str:
    """Display-only filename: strip paths, control chars, normalise unicode."""
    name = unicodedata.normalize("NFC", name)
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    name = name.strip().strip(".")
    if not name:
        raise ValidationError("filename is empty after sanitisation")
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: max_len - len(ext) - 1] + "." + ext) if dot and len(ext) < 10 else name[:max_len]
    return name


def download_content_type(mime: str) -> str:
    # never hand out text/html-ish types; markdown is served as plain text
    if mime in (MIME_TEXT, MIME_MARKDOWN):
        return "text/plain; charset=utf-8"
    return mime


def normalize_email(email: Optional[str]) -> Optional[str]:
    if not email:
        return None
    email = email.strip().lower()
    if len(email) > 254 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return None
    return email


def extension_of(filename: str) -> str:
    _, dot, ext = filename.rpartition(".")
    return f".{ext.lower()}" if dot else ""


def validate_init(req: InitRequest, max_bytes: int) -> InitRequest:
    filename = sanitize_filename(req.filename)
    if req.size <= 0:
        raise ValidationError("size must be positive")
    if req.size > max_bytes:
        raise ValidationError(f"file exceeds max size of {max_bytes} bytes", code="too_large")
    if req.mime not in ALLOWED_TYPES:
        raise ValidationError(f"unsupported type {req.mime}", code="unsupported_type")
    if extension_of(filename) not in ALLOWED_TYPES[req.mime]:
        raise ValidationError("file extension does not match declared type", code="unsupported_type")
    if not _SHA256_RE.fullmatch(req.sha256):
        raise ValidationError("sha256 must be 64 lowercase hex chars")
    return InitRequest(filename=filename, size=req.size, mime=req.mime, sha256=req.sha256, comment=req.comment)


def sniff_mime(head: bytes, whole: Optional[bytes] = None) -> Optional[str]:
    """Detect the real type from content (magic bytes), never from the name.

    `head` is the first few KB. For ZIP-based formats `whole` is needed to look
    inside the archive. Returns None for unknown/binary content.
    """
    if head.startswith(b"%PDF-"):
        return MIME_PDF
    if head.startswith(b"PK\x03\x04"):
        if whole is None:
            return None
        try:
            with zipfile.ZipFile(io.BytesIO(whole)) as zf:
                names = set(zf.namelist())
        except zipfile.BadZipFile:
            return None
        if "word/document.xml" in names and "[Content_Types].xml" in names:
            return MIME_DOCX
        return None
    if b"\x00" in head:
        return None
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # tolerate a multi-byte char cut at the end of the sniff window
        if exc.start < len(head) - 4:
            return None
    return MIME_TEXT


def check_zip_limits(data: bytes, max_total: int = 512 * 1024 * 1024,
                     max_entries: int = 10_000, max_ratio: int = 200) -> Optional[str]:
    """Zip-bomb guard for ZIP-based formats. Returns a rejection reason or None.

    Only reads the central directory (declared sizes); the extractor's memory
    limit is the second line of defence against lying headers.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile:
        return "corrupt archive"
    if len(infos) > max_entries:
        return "archive has too many entries"
    total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            return "encrypted archives are not allowed"
        total += info.file_size
        if info.compress_size and info.file_size / info.compress_size > max_ratio:
            return "suspicious compression ratio"
    if total > max_total:
        return "archive expands beyond limit"
    return None


def mime_compatible(declared: str, sniffed: Optional[str]) -> bool:
    if sniffed is None:
        return False
    if declared in (MIME_TEXT, MIME_MARKDOWN):
        return sniffed == MIME_TEXT
    return declared == sniffed


# ---------------------------------------------------------------- audit + usage
@dataclass
class AuditEvent:
    tenant_id: str
    actor_id: str
    action: str
    file_id: Optional[str] = None
    details: dict = field(default_factory=dict)
    trace_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    id: Optional[int] = None

    def public(self) -> dict:
        return {"id": self.id, "at": self.created_at, "actor": self.actor_id, "action": self.action,
                "file_id": self.file_id, "details": self.details, "trace_id": self.trace_id}


# Daily usage per tenant. Counters are counted from audit events (the rule below is the
# only place that says which actions count; the rollup takes it from here), snapshots are
# taken from current state.
COUNTERS = ("uploads", "downloads", "searches", "asks", "llm_tokens")
SNAPSHOTS = ("storage_bytes", "files", "versions", "users")
ACTION_COUNTERS = {  # audit action -> counter
    "file.upload_started": "uploads", "version.upload_started": "uploads",
    "file.download": "downloads", "search": "searches", "ask": "asks",
}
LLM_TOKENS_ACTION = "ask"  # llm_tokens = sum of details["tokens"] of these events


@dataclass
class UsageDay:
    tenant_id: str
    day: str  # YYYY-MM-DD (UTC)
    storage_bytes: int = 0
    files: int = 0
    versions: int = 0
    users: int = 0
    uploads: int = 0
    downloads: int = 0
    searches: int = 0
    asks: int = 0
    llm_tokens: int = 0


def day_bounds(d: date) -> tuple[float, float]:
    """[start, end) of a UTC day, as epoch seconds."""
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
    return start, start + 86400


# ---------------------------------------------------------------- billing (ADR 53, GLOSSARY "Billing")
_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def parse_period(value: object) -> str:
    """A billing period: a calendar month in UTC, written 'YYYY-MM'."""
    if not isinstance(value, str) or not _PERIOD.fullmatch(value):
        raise ValidationError("period must be a month written YYYY-MM")
    return value


def period_bounds(period: str) -> tuple[date, date]:
    """A billing period's first day and the first day of the next one."""
    first = datetime.strptime(period + "-01", "%Y-%m-%d").date()
    return first, (first.replace(day=28) + timedelta(days=4)).replace(day=1)


@dataclass
class ClosedPeriod:
    """A tenant's meters for a billing period, frozen by the close: billed as they are, never recomputed."""
    tenant_id: str
    period: str
    closed_at: float
    seats: int
    storage_gb_months: Decimal
    ai_tokens: dict[str, tuple[int, int]]     # model -> (input, output)
    seat_list: list[Optional[str]]            # user ids; None for a purged user (seat_erased_on says when)
    seat_erased_on: list[Optional[str]] = field(default_factory=list)
    pushed_at: Optional[float] = None


def seat_label(user_id: Optional[str], erased_on: Optional[str]) -> str:
    """How a seat reads in a list: the user's id, or for a purged user only when they were erased."""
    return user_id if user_id else f"an erased user (purged on {erased_on})"


_AI_METER = re.compile(r"^ai_(input|output):[\w.:/@-]{1,100}$")
MAX_ADJUSTMENT = Decimal(10) ** 12


@dataclass
class Adjustment:
    """A correction to a closed billing period, recorded apart with its reason (GLOSSARY "Adjustment")."""
    tenant_id: str
    period: str
    meter: str            # seats, storage, ai_input:<model> or ai_output:<model>
    amount: Decimal       # signed, 3 decimals
    reason: str
    actor_id: str
    created_at: float


def parse_adjustment(meter: object, amount: object, reason: object) -> tuple[str, Decimal, str]:
    """Validate an adjustment's meter, amount and reason (an operator's input)."""
    if not isinstance(meter, str) or not (meter in ("seats", "storage") or _AI_METER.fullmatch(meter)):
        raise ValidationError("meter must be seats, storage, ai_input:<model> or ai_output:<model>")
    try:
        value = Decimal(str(amount)).quantize(Decimal("0.001"))
    except (ArithmeticError, ValueError):
        raise ValidationError("amount must be a number") from None
    if value == 0 or abs(value) > MAX_ADJUSTMENT or not value.is_finite():
        raise ValidationError("amount must be a non-zero number")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValidationError("a reason (up to 500 characters) is required")
    return meter, value, reason.strip()

