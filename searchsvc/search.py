"""Hybrid search: BM25 + vector kNN, fused with reciprocal rank fusion (RRF)."""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import time
from concurrent.futures import Executor, Future
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional, Sequence, TypeVar, cast

from . import metrics
from .domain import (
    MIME_DOCX,
    MIME_MARKDOWN,
    MIME_PDF,
    MIME_TEXT,
    User,
    ValidationError,
    decode_cursor,
    encode_cursor,
)
from .ports import Embedder, FacetBucket, Hit, SearchIndex

log = logging.getLogger(__name__)

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService
    from .ports import DirectoryRepo

T = TypeVar("T")
MAX_QUERY_CHARS = 512
MAX_K = 50
# Every page of a search fuses the same number of chunks, so pages of one query
# line up (RRF ranks shift with depth). Results past this window aren't reachable.
SEARCH_WINDOW = MAX_K * 5


def rrf(result_lists: Sequence[Sequence[Hit]], k_const: int = 60) -> list[tuple[str, float, dict]]:
    """score(d) = sum over lists of 1 / (k + rank(d)), rank starting at 1."""
    scores: dict[str, float] = {}
    sources: dict[str, dict] = {}
    for hits in result_lists:
        for rank, hit in enumerate(hits, start=1):
            scores[hit.id] = scores.get(hit.id, 0.0) + 1.0 / (k_const + rank)
            # keep the source that carries a highlight if we have one
            if hit.id not in sources or (hit.source.get("highlight") and not sources[hit.id].get("highlight")):
                sources[hit.id] = hit.source
    return sorted(((i, s, sources[i]) for i, s in scores.items()), key=lambda t: (-t[1], t[0]))


def snippet(source: dict, max_chars: int = 240) -> str:
    if source.get("highlight"):
        return source["highlight"]
    text = source.get("text", "")
    return text if len(text) <= max_chars else text[:max_chars].rsplit(" ", 1)[0] + "…"


TYPES = {"pdf": [MIME_PDF], "docx": [MIME_DOCX], "text": [MIME_TEXT], "markdown": [MIME_MARKDOWN]}
_MIME_TO_TYPE = {m: t for t, ms in TYPES.items() for m in ms}


def type_of(mime: Optional[str]) -> Optional[str]:
    return _MIME_TO_TYPE.get(mime or "", mime)


def validate_query(query: str) -> str:
    query = (query or "").strip()
    if not query:
        raise ValidationError("query must not be empty")
    if len(query) > MAX_QUERY_CHARS:
        raise ValidationError("query too long")
    return query


def _day(value: Optional[str], name: str) -> Optional[str]:
    if not value:
        return None
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ValidationError(f"{name} must be a date like 2026-10-31") from None
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).isoformat()


@dataclass(frozen=True)
class SearchFilters:
    """User-facing filters. The tenant/visibility filter is always added on top."""
    types: tuple[str, ...] = ()
    owner: Optional[str] = None  # a user id
    scope: str = "all"  # all | mine | shared
    after: Optional[str] = None  # YYYY-MM-DD, inclusive (upload date)
    before: Optional[str] = None  # YYYY-MM-DD, exclusive

    @classmethod
    def parse(cls, types: Optional[str] = None, owner: Optional[str] = None, scope: Optional[str] = None,
              after: Optional[str] = None, before: Optional[str] = None) -> "SearchFilters":
        parsed = tuple(dict.fromkeys(t.strip().lower() for t in (types or "").split(",") if t.strip()))
        unknown = [t for t in parsed if t not in TYPES]
        if unknown:
            raise ValidationError(f"unknown type(s): {', '.join(unknown)}; use {', '.join(TYPES)}")
        scope = (scope or "all").lower()
        if scope not in ("all", "mine", "shared"):
            raise ValidationError("scope must be all, mine or shared")
        if owner is not None and not re.match(r"^[A-Za-z0-9_-]{1,64}$", owner):
            raise ValidationError("invalid owner")
        f = cls(types=parsed, owner=owner or None, scope=scope, after=after or None, before=before or None)
        start, end = _day(f.after, "after"), _day(f.before, "before")  # also validates both
        if start and end and start >= end:
            raise ValidationError("after must be earlier than before")
        return f

    def without(self, *names: str) -> "SearchFilters":
        defaults = {"types": (), "owner": None, "scope": "all", "after": None, "before": None}
        return replace(self, **{n: defaults[n] for n in names})

    def to_index_filters(self, user: User) -> dict:
        f: dict = {"tenant_id": user.tenant_id, "principal": user.user_id}  # mandatory, server-side
        if self.types:
            f["mime"] = [m for t in self.types for m in TYPES[t]]
        if self.scope == "mine":
            f["owner_id"] = user.user_id
        elif self.scope == "shared":
            f["not_owner_id"] = user.user_id
        if self.owner:
            if f.get("owner_id") not in (None, self.owner):
                f["owner_id"] = "!no-match"  # scope=mine + someone else's id: empty result
            else:
                f["owner_id"] = self.owner
        if self.after:
            f["created_from"] = _day(self.after, "after")
        if self.before:
            f["created_to"] = _day(self.before, "before")
        return f

    def public(self) -> dict:
        return {"types": list(self.types), "owner": self.owner, "scope": self.scope,
                "after": self.after, "before": self.before}


def _done(fn: Callable[..., T], *args: Any) -> Future[T]:
    """Run now, wrapped in a finished Future (no pool configured)."""
    f: Future = Future()
    try:
        f.set_result(fn(*args))
    except BaseException as exc:  # noqa: BLE001 - re-raised by .result()
        f.set_exception(exc)
    return f


def _fingerprint(query: str, mode: str, k: int, filters: "SearchFilters") -> str:
    raw = json.dumps([query, mode, k, filters.public()], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def _read_cursor(cursor: Optional[str], fingerprint: str) -> int:
    """Only valid for the query, mode, k and filters it came from.
    Not a security token: every page is access-checked by retrieve()."""
    def read(data: dict) -> int:
        offset = data["o"]
        if data["h"] != fingerprint or type(offset) is not int or not 0 < offset < SEARCH_WINDOW:
            raise ValueError  # another search's cursor, or a made-up offset
        return offset
    return decode_cursor(cursor, read) or 0


class EmbeddingCheck:
    """Does the live index hold vectors from the model we embed with? A query vector from
    one model compared with chunk vectors from another ranks noise, and an index worker
    would write a mix. Re-read every `ttl_s`: `reindex --swap` changes it without a restart."""

    def __init__(self, index: SearchIndex, embedder: Embedder, ttl_s: float = 60,
                 clock: Callable[[], float] = time.monotonic):
        self.index = index
        self.embedder = embedder
        self.ttl_s = ttl_s
        self.clock = clock
        self._next = 0.0
        self._problem: Optional[str] = None

    def mismatch(self) -> Optional[str]:
        """None when they match (or the index can't be asked right now: keep the last answer)."""
        if self.clock() >= self._next:
            self._next = self.clock() + self.ttl_s
            try:
                live = self.index.embedding_model()
            except Exception:  # noqa: BLE001 - an index outage shows up in the search itself
                return self._problem
            problem = None if live == self.embedder.model else (
                f"the search index holds {live} vectors, but the embedder is {self.embedder.model}: "
                "vector search is off until `python -m searchsvc reindex --into <new> --swap`")
            if problem != self._problem:
                (log.error if problem else log.info)(problem or "search index and embedder match again")
            self._problem = problem
        return self._problem


class SearchService:
    def __init__(self, index: SearchIndex, embedder: Embedder, directory: Optional[DirectoryRepo] = None,
                 audit: Optional[AuditService] = None,
                 pool: Optional[Executor] = None, facet_files_per_bucket: int = 200,
                 check: Optional[EmbeddingCheck] = None):
        self.index = index
        self.embedder = embedder
        self.check = check
        self.directory = directory  # optional: access check + owner display names
        self.audit = audit
        # Fan-out for one search: keyword query, embed + vector query, facet
        # queries run concurrently (each bounded by the index's search timeout).
        # Tasks never submit to the pool themselves, so it can't deadlock.
        self.pool = pool
        self.facet_files_per_bucket = facet_files_per_bucket

    def _spawn(self, fn: Callable[..., T], *args: Any) -> Future[T]:
        if self.pool is None:
            return _done(fn, *args)
        ctx = contextvars.copy_context()  # keep the trace id in logs from pool threads
        return cast("Future[T]", self.pool.submit(ctx.run, fn, *args))  # ctx.run(fn, ...) returns fn's T

    def _vector(self, query: str, filters: dict, depth: int) -> list[Hit]:
        """The vector half. Without a usable query vector, search answers keyword-only
        instead of failing: the keyword half is still a good answer."""
        if self.check is not None and self.check.mismatch():
            metrics.SEARCH_VECTOR_SKIPPED.inc(reason="model_mismatch")
            return []
        try:
            vector = self.embedder.embed([query], kind="query")[0]
        except Exception:  # noqa: BLE001 - the embedding service down or slow
            log.warning("query embedding failed; answering keyword-only", exc_info=True)
            metrics.SEARCH_VECTOR_SKIPPED.inc(reason="embedder_error")
            return []
        return self.index.knn(vector, filters, depth)

    # ------------------------------------------------------------ retrieval (shared with /ask)
    def retrieve(self, user: User, query: str, depth: int, mode: str = "hybrid",
                 filters: Optional["SearchFilters"] = None) -> list[tuple[str, float, dict]]:
        """Fused, access-checked chunks (several per file allowed), best first."""
        query_filters = (filters or SearchFilters()).to_index_filters(user)
        # in parallel: the keyword query, and embedding the query + the vector query
        futures = []
        if mode in ("hybrid", "lexical"):
            futures.append(self._spawn(self.index.lexical, query, query_filters, depth))
        if mode in ("hybrid", "vector"):
            futures.append(self._spawn(self._vector, query, query_filters, depth))
        fused = rrf([f.result() for f in futures])

        # The index is eventually consistent (deletes, share revocations and
        # version swaps are applied asynchronously). Postgres is the source of
        # truth: keep only files the user can still see, and only chunks of
        # each file's *current* version, before anything reaches the user.
        if self.directory is not None and fused:
            file_ids = list(dict.fromkeys(src["file_id"] for _, _, src in fused))
            current = self.directory.visible_file_ids(user.tenant_id, user.user_id, file_ids)
            dropped = len(file_ids) - len(current)
            if dropped:
                metrics.SEARCH_FILTERED.inc(dropped)
            fused = [f for f in fused
                     if f[2]["file_id"] in current and f[2].get("version", current[f[2]["file_id"]])
                     == current[f[2]["file_id"]]]
        return fused

    def search(self, user: User, query: str, k: int = 10, mode: str = "hybrid",
               filters: Optional["SearchFilters"] = None, facets: bool = False,
               cursor: Optional[str] = None) -> dict:
        query = validate_query(query)
        if mode not in ("hybrid", "lexical", "vector"):
            raise ValidationError("mode must be hybrid, lexical or vector")
        k = max(1, min(int(k), MAX_K))
        filters = filters or SearchFilters()
        fingerprint = _fingerprint(query, mode, k, filters)
        offset = _read_cursor(cursor, fingerprint)
        facet_queries = self._start_facets(user, query, filters) if facets else None  # overlap with retrieval
        fused = self.retrieve(user, query, depth=SEARCH_WINDOW, mode=mode, filters=filters)

        # best chunk per file, in fused order
        candidates: list[tuple[str, float, dict]] = []
        seen: set[str] = set()
        for _id, score, src in fused:
            fid = src["file_id"]
            if fid not in seen:
                seen.add(fid)
                candidates.append((fid, score, src))

        results = []
        for fid, score, src in candidates[offset:offset + k]:
            results.append({
                "file_id": fid, "filename": src.get("filename"), "page": src.get("page"),
                "chunk_no": src.get("chunk_no"), "snippet": snippet(src), "score": round(score, 6),
                "owner_id": src.get("owner_id"), "shared": src.get("owner_id") != user.user_id,
                "version": src.get("version"), "type": type_of(src.get("mime")),
            })
        names = self._owner_names([r["owner_id"] for r in results])
        for r in results:
            r["owner_name"] = names.get(r["owner_id"], r["owner_id"])
        more = len(candidates) > offset + k
        body = {"query": query, "mode": mode, "filters": filters.public(), "results": results,
                "next_cursor": encode_cursor({"o": offset + k, "h": fingerprint}) if more else None}
        if facet_queries is not None:
            body["facets"] = self._facets(user, facet_queries)
        if self.audit is not None:
            self.audit.record(user, "search", query=query[:200], results=len(results))
        return body

    def _owner_names(self, owner_ids: Iterable[object]) -> dict[str, str]:
        if self.directory is None:
            return {}
        accounts = self.directory.get_accounts(sorted({o for o in owner_ids if isinstance(o, str) and o}))
        return {uid: (a.display_name or a.email or uid) for uid, a in accounts.items()}

    FACET_SIZE = 10

    def _start_facets(self, user: User, query: str, filters: "SearchFilters") -> tuple[Future, Future]:
        # Each facet ignores its own filter, so the UI can offer the other options
        # of a selected facet (standard multi-select behaviour). A few spare
        # buckets: some may empty out after the access check.
        size, per = self.FACET_SIZE + 5, self.facet_files_per_bucket
        return (
            self._spawn(self.index.facets, query, filters.without("types").to_index_filters(user), size, per),
            self._spawn(self.index.facets, query, filters.without("owner", "scope").to_index_filters(user), size, per),
        )

    def _facets(self, user: User, queries: tuple[Future, Future]) -> dict:
        """Counts of matching *files* per type and owner, counting only files the
        user can still see. The index lags behind Postgres (deletes, revoked
        shares), so its own counts can disagree with the results.

        When a bucket has more files than the index returned ids for, the count
        is scaled from that sample and marked `approximate`."""
        by_type = queries[0].result()["mime"]
        by_owner = queries[1].result()["owner_id"]
        visible: Optional[set[str]] = None
        if self.directory is not None:
            ids = list(dict.fromkeys(f for b in (*by_type, *by_owner) for f in b.file_ids))
            visible = set(self.directory.visible_file_ids(user.tenant_id, user.user_id, ids)) if ids else set()

        def recount(b: FacetBucket) -> tuple[int, bool]:
            if visible is None:
                return b.files, False
            seen = sum(1 for f in b.file_ids if f in visible)
            if len(b.file_ids) < self.facet_files_per_bucket:
                return seen, False  # we saw every file in the bucket
            return round(b.files * seen / len(b.file_ids)), True

        types: dict[str, list] = {}
        for b in by_type:
            n, approx = recount(b)
            t = types.setdefault(type_of(b.value) or b.value, [0, False])
            t[0] += n
            t[1] = t[1] or approx
        owners = [(b.value, *recount(b)) for b in by_owner]
        names = self._owner_names([o for o, n, _ in owners if n])

        def entry(value: str, n: int, approx: bool, **extra: Any) -> dict:
            e = {"value": value, **extra, "count": n}
            if approx:
                e["approximate"] = True
            return e
        return {
            "type": [entry(t, n, a) for t, (n, a) in sorted(types.items(), key=lambda x: (-x[1][0], x[0])) if n]
            [:self.FACET_SIZE],
            "owner": [entry(o, n, a, name="you" if o == user.user_id else names.get(o, o))
                      for o, n, a in sorted(owners, key=lambda x: (-x[1], x[0])) if n][:self.FACET_SIZE],
        }
