"""Pipeline stages: scan -> extract (+OCR, chunk) -> index, plus delete handling.

Every stage is idempotent: it checks the record's status before doing work and
moves it forward with a conditional transition, so redelivered messages are no-ops.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Sequence

from . import artifacts, metrics
from .config import Settings
from .domain import (
    DEAD,
    MIME_DOCX,
    MIME_PDF,
    Chunk,
    FileRecord,
    FileStatus,
    PermanentError,
    ReasonCode,
    check_zip_limits,
    mime_compatible,
    sniff_mime,
)
from .ending import end_version
from .messages import stage_message
from .obs import log_fields
from .ports import Embedder, Extractor, FileRepo, ObjectStore, OcrEngine, Scanner, SearchIndex

if TYPE_CHECKING:  # for annotations only
    from .embedding_check import EmbeddingCheck

log = logging.getLogger(__name__)


def chunk_pages(pages: list[str], size: int, overlap: int) -> list[Chunk]:
    """Sliding window over words; each chunk records the page it starts on (1-based)."""
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("require size > 0 and 0 <= overlap < size")
    words: list[tuple[str, int]] = []
    for page_no, text in enumerate(pages, start=1):
        words.extend((w, page_no) for w in text.split())
    chunks: list[Chunk] = []
    step = size - overlap
    start = 0
    while start < len(words):
        window = words[start:start + size]
        chunks.append(Chunk(chunk_no=len(chunks), page=window[0][1],
                            text=" ".join(w for w, _ in window)))
        if start + size >= len(words):
            break
        start += step
    return chunks


def _iter_slices(data: bytes, size: int = 1 << 20) -> Iterator[bytes]:
    for i in range(0, len(data), size):
        yield data[i:i + size]


class _Stage:
    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.repo = repo
        self.store = store
        self.clock = clock

    def _load(self, payload: dict, expected: FileStatus) -> Optional[FileRecord]:
        rec = self.repo.get(payload["file_id"], payload.get("version"))
        if rec is None or rec.deleted or rec.status != expected:
            log.info("skip %s: status=%s expected=%s", payload.get("file_id"),
                     rec.status.value if rec else None, expected.value)
            return None
        return rec

    def _is_dead(self, rec: FileRecord) -> bool:
        """Deleted, failed or rejected meanwhile: its bytes were (or will be) purged, so a stage
        that lost its status change must remove what it just wrote."""
        latest = self.repo.get(rec.file_id, rec.version)
        return latest is not None and (latest.deleted or latest.status in DEAD)

    def _fail(self, rec: FileRecord, from_status: FileStatus, reason: str, code: str) -> None:
        log.warning("file %s v%s failed: %s", rec.file_id, rec.version, reason)
        end_version(self.repo, self.s, rec, [from_status], FileStatus.FAILED,
                    reason=reason, reason_code=code, now=self.clock())


class ScanStage(_Stage):
    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore, scanner: Scanner,
                 clock: Callable[[], float] = time.time):
        super().__init__(settings, repo, store, clock)
        self.scanner = scanner

    def handle(self, payload: dict) -> None:
        rec = self._load(payload, FileStatus.UPLOADED)
        if rec is None:
            return
        key = rec.object_key
        data = self.store.get_bytes(self.s.untrusted_bucket, key)

        problem = self._content_problem(rec, data)
        if problem is None:
            result = self.scanner.scan(_iter_slices(data))
            if result.too_large:
                problem = (ReasonCode.TOO_LARGE, "too large for the virus scanner")
            elif not result.clean:
                problem = (ReasonCode.MALWARE, f"malware detected: {result.signature or 'unknown'}")
        if problem:
            self._quarantine(rec, *problem)
            return

        # Write the bytes we scanned, not a copy of the stored object: the upload URL
        # stays valid for a while, so the object can be replaced after we read it.
        self.store.put_bytes(self.s.clean_bucket, key, data, rec.mime)
        msg = stage_message(self.s.topics.scanned, rec.file_id, rec.version)
        ok = self.repo.transition(rec.file_id, [FileStatus.UPLOADED], FileStatus.SCANNED,
                                  outbox=[msg], version=rec.version, updated_at=self.clock())
        # nothing downstream ever reads the untrusted bucket again
        self.store.delete(self.s.untrusted_bucket, key)
        if not ok and self._is_dead(rec):
            self.store.delete(self.s.clean_bucket, key)  # deleted or failed mid-scan: leave no copy

    def _content_problem(self, rec: FileRecord, data: bytes) -> Optional[tuple[str, str]]:
        """(reason_code, reason) or None."""
        if len(data) != rec.size:
            return ReasonCode.SIZE_MISMATCH, "size changed after upload"
        if len(data) > self.s.max_file_bytes:
            return ReasonCode.TOO_LARGE, "file too large"
        if hashlib.sha256(data).hexdigest() != rec.sha256:
            return ReasonCode.CHECKSUM_MISMATCH, "content changed after upload"
        sniffed = sniff_mime(data[:8192], data)
        if not mime_compatible(rec.mime, sniffed):
            return ReasonCode.TYPE_MISMATCH, f"content does not match declared type (detected {sniffed or 'unknown'})"
        if rec.mime == MIME_DOCX:
            problem = check_zip_limits(data)
            if problem:
                return ReasonCode.ARCHIVE_REJECTED, problem
        return None

    def _quarantine(self, rec: FileRecord, code: str, reason: str) -> None:
        metrics.SCAN_REJECTED.inc(reason=code)
        end_version(self.repo, self.s, rec, [FileStatus.UPLOADED], FileStatus.REJECTED,
                    reason=reason, reason_code=code, now=self.clock(), store=self.store)


class ExtractStage(_Stage):
    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore, extractor: Extractor, ocr: OcrEngine,
                 clock: Callable[[], float] = time.time):
        super().__init__(settings, repo, store, clock)
        self.extractor = extractor
        self.ocr = ocr

    def handle(self, payload: dict) -> None:
        rec = self._load(payload, FileStatus.SCANNED)
        if rec is None:
            return
        data = self.store.get_bytes(self.s.clean_bucket, rec.object_key)
        try:
            result = self.extractor.extract(data, rec.mime, max_pages=self.s.max_pages)
        except PermanentError as exc:
            self._fail(rec, FileStatus.SCANNED, f"extraction failed: {exc}", ReasonCode.EXTRACTION_FAILED)
            return

        pages = list(result.pages)
        count = result.page_count if result.page_count is not None else len(pages)
        if count > self.s.max_pages:
            self._fail(rec, FileStatus.SCANNED, f"too many pages ({count})", ReasonCode.TOO_MANY_PAGES)
            return

        ocr_pages = [i for i, t in enumerate(pages) if len(t.strip()) < self.s.ocr_min_chars_per_page]
        if ocr_pages and rec.mime == MIME_PDF:
            # one page at a time, so a long scan stops at the budget instead of
            # outliving Kafka's poll interval (redelivered, starts over) and STUCK_AFTER_S
            deadline = self.clock() + self.s.ocr_budget_s
            for n, page in enumerate(ocr_pages):
                if self.clock() >= deadline:
                    log.warning("file %s v%s: OCR budget (%ss) used up, %d of %d pages left without OCR",
                                rec.file_id, rec.version, self.s.ocr_budget_s, len(ocr_pages) - n, len(ocr_pages))
                    break
                try:
                    # capped to what's left, so OCR never outlives its budget (checked against STUCK_AFTER_S)
                    found = self.ocr.ocr(data, rec.mime, [page], timeout_s=deadline - self.clock())
                except PermanentError as exc:  # this page crashed or timed out the sandbox: keep its text as is
                    log.warning("file %s v%s: OCR of page %d failed: %s", rec.file_id, rec.version, page + 1, exc)
                    continue
                for i, text in found.items():
                    # OCR only adds, never replaces: on a page with real but short text it mostly
                    # reads that text back, sometimes wrongly (z -> 2, an extra character), and a
                    # replaced token can't be found by exact search. A scanned page (no text) or
                    # an image full of text gives much more than the embedded text: keep both.
                    real = pages[i].strip()
                    if len(text.strip()) > 2 * len(real):
                        pages[i] = f"{pages[i]}\n{text}" if real else text

        chunks = chunk_pages(pages, self.s.chunk_words, self.s.chunk_overlap)
        if not chunks:
            self._fail(rec, FileStatus.SCANNED, "no extractable text", ReasonCode.NO_TEXT)
            return

        artifact = {
            "file_id": rec.file_id, "version": rec.version, "metadata": result.metadata,
            "pages": len(pages), "ocr_pages": len(ocr_pages) if rec.mime == MIME_PDF else 0,
            "chunks": [{"chunk_no": c.chunk_no, "page": c.page, "text": c.text} for c in chunks],
        }
        artifacts.write(self.store, self.s, rec, json.dumps(artifact).encode())
        msg = stage_message(self.s.topics.extracted, rec.file_id, rec.version)
        ok = self.repo.transition(rec.file_id, [FileStatus.SCANNED], FileStatus.EXTRACTED,
                                  outbox=[msg], version=rec.version, updated_at=self.clock())
        if not ok and self._is_dead(rec):
            artifacts.discard(self.store, self.s, rec)


def chunk_documents(rec: FileRecord, chunks: Sequence[dict], embedder: Embedder, batch: int = 64,
                    in_budget: Callable[[], bool] = lambda: True) -> list[dict]:
    """A version's search documents: its artifact's chunks, embedded. Deterministic `_id`s,
    so indexing again (a retry, `reindex`) overwrites instead of duplicating.

    Once `in_budget()` turns false, the remaining chunks get no vector: they're still found
    by keyword search, and vector search skips them (Elasticsearch: no `embedding` field)."""
    created = datetime.fromtimestamp(rec.created_at, tz=timezone.utc).isoformat()
    docs = []
    for i in range(0, len(chunks), batch):
        part = chunks[i:i + batch]
        texts = [c["text"] for c in part]
        vectors = embedder.embed(texts, kind="document") if in_budget() else [None] * len(part)
        for c, vec in zip(part, vectors, strict=True):  # one vector per chunk, or fail
            doc = {
                "_id": f"{rec.file_id}:{rec.version}:{c['chunk_no']}",
                "file_id": rec.file_id, "version": rec.version, "chunk_no": c["chunk_no"],
                "owner_id": rec.owner_id, "tenant_id": rec.tenant_id, "acl": list(rec.acl),
                "filename": rec.filename, "mime": rec.mime, "page": c["page"], "text": c["text"],
                "created_at": created,
            }
            if vec is not None:
                doc["embedding"] = vec
            docs.append(doc)
    return docs


class EmbeddingMismatch(SystemExit):
    """Stops the index worker: not an Exception, so StageRunner neither retries nor commits
    the message; it's redelivered once the embedder and the index agree again."""


class IndexStage(_Stage):
    BATCH = 64

    def __init__(self, settings: Settings, repo: FileRepo, store: ObjectStore, embedder: Embedder, index: SearchIndex,
                 clock: Callable[[], float] = time.time, check: Optional[EmbeddingCheck] = None):
        super().__init__(settings, repo, store, clock)
        self.embedder = embedder
        self.index = index
        self.check = check

    def handle(self, payload: dict) -> None:
        rec = self._load(payload, FileStatus.EXTRACTED)
        if rec is None:
            return
        # every message, not just at startup (re-read each minute): this worker's vectors
        # must match the ones in the live index, which `reindex --swap` can change
        if self.check is not None and (problem := self.check.mismatch()):
            raise EmbeddingMismatch(f"worker index: {problem}")
        data = artifacts.read(self.store, self.s, rec)
        if data is None:   # retried, then dead-lettered (a failed attempt), as a store's not-found always was
            raise LookupError(f"file {rec.file_id} v{rec.version}: its artifact is in neither bucket")
        artifact = json.loads(data)
        # a time budget, like OCR's: a huge file must finish well within STUCK_AFTER_S and Kafka's
        # poll interval, or it's handed out again and starts over, forever (CPU: ~7 chunks/s)
        deadline = self.clock() + self.s.embed_budget_s
        docs = chunk_documents(rec, artifact["chunks"], self.embedder, self.BATCH,
                               in_budget=lambda: self.clock() < deadline)
        if missing := sum("embedding" not in d for d in docs):
            log.warning("file %s v%s: embedding budget (%ss) used up, %d of %d chunks keyword-only",
                        rec.file_id, rec.version, self.s.embed_budget_s, missing, len(docs))
            metrics.INDEX_CHUNKS_UNEMBEDDED.inc(missing)
        self.index.bulk_index(docs)

        # INDEXED advances files.current_version to max(current, this version)
        # in the same transaction: search switches to this version atomically
        ok = self.repo.transition(rec.file_id, [FileStatus.EXTRACTED], FileStatus.INDEXED,
                                  version=rec.version, updated_at=self.clock())
        if not ok and self._is_dead(rec):
            self.index.delete_file(rec.file_id, version=rec.version)  # deleted or failed while we were indexing
            return
        latest = self.repo.get(rec.file_id, rec.version)
        if latest is None:
            return
        # drop every older version's chunks; if a newer version already won
        # (this one finished late), that includes this version's own chunks
        if latest.current_version:
            self.index.delete_file(rec.file_id, below_version=latest.current_version)
        if sorted(latest.acl) != sorted(rec.acl):
            # shares changed while we were indexing; the files.acl event may
            # have been skipped because the file wasn't indexed yet
            self.index.set_acl(rec.file_id, latest.acl)

    def handle_acl(self, payload: dict) -> None:
        """Apply the file's *current* ACL to its chunks (idempotent, order-proof)."""
        rec = self.repo.get(payload["file_id"])
        if rec is None or rec.deleted or rec.current_version is None:
            return  # nothing searchable yet: IndexStage.handle picks up the latest ACL
        self.index.set_acl(rec.file_id, rec.acl)

    def handle_deleted(self, payload: dict) -> None:
        """Idempotent purge: a whole file (scope=file) or specific versions. The message only names them; Postgres
        says what has ended (invariant 3) and where its bytes are: every stage worker may write the retry topics, and
        the retrier republishes into the topic a message names, so a forged deletion must find nothing live to
        delete. A version is purged only when its record is dead (and, for a whole file, the file deleted); its keys
        and upload id come from that record, never from the message."""
        file_id = payload["file_id"]
        records = {r.version: r for r in self.repo.list_versions(file_id)}
        named: list[dict[str, Any]] | None = payload.get("versions")
        if named is None:  # legacy single-version payload: its version is the one with that key
            named = [{"version": next((r.version for r in records.values() if r.object_key == payload.get("key")),
                                      None)}]
        whole = payload.get("scope", "file") == "file"
        ended = []
        for v in named:
            rec = records.get(v.get("version"))
            if rec is None or rec.status not in DEAD or (whole and not rec.deleted):
                metrics.DELETIONS_REFUSED.inc(kind="file")
                log.warning("deleter: refused, not ended in Postgres", extra=log_fields(
                    file_id=file_id, version=v.get("version")))
                continue
            ended.append(rec)
        if whole and ended:
            self.index.delete_file(file_id)
        for rec in ended:
            if not whole:
                self.index.delete_file(file_id, version=rec.version)
            key = rec.object_key
            if rec.upload_id:
                self.store.abort_multipart(self.s.untrusted_bucket, key, rec.upload_id)
            for bucket in (self.s.untrusted_bucket, self.s.clean_bucket, self.s.quarantine_bucket):
                self.store.delete(bucket, key)
            artifacts.delete(self.store, self.s, rec)
