import json
from dataclasses import replace

import pytest
from helpers import make_docx, make_pdf, upload

from giodat.adapters.memory import EICAR
from giodat.domain import FileStatus, PermanentError
from giodat.pipeline import chunk_pages
from giodat.ports import ExtractResult

TEXT = " ".join(f"word{i}" for i in range(60))


def payload(rec):
    return {"file_id": rec["file_id"], "version": 1}


# ------------------------------------------------------------------ chunking
class TestChunker:
    def test_sliding_window_with_overlap(self):
        chunks = chunk_pages([" ".join(str(i) for i in range(10))], size=4, overlap=1)
        assert [c.text for c in chunks] == ["0 1 2 3", "3 4 5 6", "6 7 8 9"]
        assert [c.chunk_no for c in chunks] == [0, 1, 2]

    def test_page_of_first_word(self):
        chunks = chunk_pages(["a b c", "d e f"], size=2, overlap=0)
        assert [(c.text, c.page) for c in chunks] == [("a b", 1), ("c d", 1), ("e f", 2)]

    def test_empty_and_whitespace(self):
        assert chunk_pages(["", "   \n"], size=5, overlap=1) == []

    def test_short_text_single_chunk(self):
        assert len(chunk_pages(["one two"], size=5, overlap=2)) == 1

    @pytest.mark.parametrize("size,overlap", [(0, 0), (5, 5), (5, -1)])
    def test_bad_params(self, size, overlap):
        with pytest.raises(ValueError):
            chunk_pages(["x"], size, overlap)


# ------------------------------------------------------------------ scan
def test_scan_clean_promotes_to_clean_bucket(c, alice):
    rec = upload(c, alice, "a.txt", TEXT.encode())
    c.scan_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.SCANNED
    assert c.store.head(c.settings.clean_bucket, r.object_key)
    assert c.store.head(c.settings.untrusted_bucket, r.object_key) is None
    assert c.settings.topics.scanned in [m.topic for m in c.repo.fetch_outbox()]


def test_scan_stores_the_bytes_it_scanned_not_a_later_replacement(c, alice):
    rec = upload(c, alice, "a.txt", TEXT.encode())
    key = c.repo.get(rec["file_id"]).object_key
    get_bytes = c.store.get_bytes

    def read_then_swap(bucket, k):
        data = get_bytes(bucket, k)
        # the still-valid upload URL replaces the object right after the scanner read it
        c.store.put_bytes(bucket, k, b"X" * len(data), "text/plain")
        return data
    c.store.get_bytes = read_then_swap
    c.scan_stage.handle(payload(rec))
    c.store.get_bytes = get_bytes
    assert c.repo.get(rec["file_id"]).status == FileStatus.SCANNED
    assert c.store.get_bytes(c.settings.clean_bucket, key) == TEXT.encode()


def test_scan_rejects_content_swapped_before_the_scan(c, alice):
    rec = upload(c, alice, "a.txt", TEXT.encode())
    key = c.repo.get(rec["file_id"]).object_key
    c.store.put_bytes(c.settings.untrusted_bucket, key, b"Y" * len(TEXT), "text/plain")  # same size, other bytes
    c.scan_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.REJECTED and r.reason_code == "checksum_mismatch"
    assert c.store.head(c.settings.clean_bucket, key) is None


def test_scan_eicar_quarantined(c, alice):
    rec = upload(c, alice, "virus.txt", b"hello " + EICAR)
    c.scan_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.REJECTED and "malware" in r.reason
    assert c.store.head(c.settings.quarantine_bucket, r.object_key)
    assert c.store.head(c.settings.untrusted_bucket, r.object_key) is None
    assert c.store.head(c.settings.clean_bucket, r.object_key) is None


def test_scan_type_mismatch_quarantined_without_av(c, alice):
    rec = upload(c, alice, "fake.pdf", b"MZ\x90\x00 this is an exe" * 3)
    c.scan_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.REJECTED and "does not match" in r.reason
    assert c.scanner.calls == 0  # cheap checks first


def test_scan_skips_if_not_uploaded(c, alice):
    rec = upload(c, alice, "a.txt", TEXT.encode())
    c.scan_stage.handle(payload(rec))
    c.scan_stage.handle(payload(rec))  # redelivery
    assert c.scanner.calls == 1


def test_scan_cleans_up_if_deleted_meanwhile(c, alice):
    rec = upload(c, alice, "a.txt", TEXT.encode())
    original = c.repo.transition

    def delete_first(file_id, from_statuses, to_status, outbox=(), **fields):
        original(file_id, list(FileStatus), FileStatus.DELETED)
        return original(file_id, from_statuses, to_status, outbox, **fields)
    c.repo.transition = delete_first
    c.scan_stage.handle(payload(rec))
    key = c.repo.get(rec["file_id"]).object_key
    assert c.store.head(c.settings.clean_bucket, key) is None


# ------------------------------------------------------------------ extract
def scanned(c, user, name, data):
    rec = upload(c, user, name, data)
    c.scan_stage.handle(payload(rec))
    return rec


def artifact(c, rec):
    r = c.repo.get(rec["file_id"])
    return json.loads(c.store.get_bytes(c.settings.artifacts_bucket, r.artifact_key))


def test_extract_pdf_pages_and_chunks(c, alice):
    rec = scanned(c, alice, "doc.pdf", make_pdf(["alpha beta gamma delta", "epsilon zeta eta theta"]))
    c.extract_stage.handle(payload(rec))
    assert c.repo.get(rec["file_id"]).status == FileStatus.EXTRACTED
    art = artifact(c, rec)
    assert art["pages"] == 2
    assert "alpha" in art["chunks"][0]["text"] and "theta" in art["chunks"][-1]["text"]


def test_extract_docx(c, alice):
    rec = scanned(c, alice, "doc.docx", make_docx(["Quarterly revenue grew", "Costs fell"]))
    c.extract_stage.handle(payload(rec))
    assert "Quarterly revenue grew" in artifact(c, rec)["chunks"][0]["text"]


def test_extract_ocr_fills_empty_pdf_pages(c, alice):
    class StubOcr:
        def __init__(self):
            self.asked = None

        def ocr(self, data, mime, pages, timeout_s=None):
            self.asked = list(pages)
            return {i: "scanned invoice total due" for i in pages}

    c.extract_stage.ocr = StubOcr()
    rec = scanned(c, alice, "scan.pdf", make_pdf(["real text on page one", ""]))
    c.extract_stage.handle(payload(rec))
    assert c.extract_stage.ocr.asked == [1]
    texts = " ".join(ch["text"] for ch in artifact(c, rec)["chunks"])
    assert "invoice" in texts


@pytest.mark.parametrize("misread", [
    "facet 2299f3856e6 pdf",    # same length: z -> 2
    "facet z2099f3856e6 pdf",   # one character longer (made the e2e facet test flaky)
    "facet z299f3856e6 pdf.\n",  # trailing noise
])
def test_extract_ocr_never_replaces_short_real_text(c, alice, misread):
    # a page with a little embedded text is OCR'd too; a misread of the same text
    # must not replace it, or exact searches for it fail
    class MisreadingOcr:
        def ocr(self, data, mime, pages, timeout_s=None):
            return {i: misread for i in pages}

    c.extract_stage.ocr = MisreadingOcr()
    c.extract_stage.s = replace(c.extract_stage.s, ocr_min_chars_per_page=50)
    rec = scanned(c, alice, "short.pdf", make_pdf(["facet z299f3856e6 pdf"]))
    c.extract_stage.handle(payload(rec))
    texts = " ".join(ch["text"] for ch in artifact(c, rec)["chunks"])
    assert texts == "facet z299f3856e6 pdf"  # the embedded text, untouched


def test_extract_ocr_adds_text_from_an_image_next_to_a_caption(c, alice):
    class ImageOcr:
        def ocr(self, data, mime, pages, timeout_s=None):
            return {i: "Figure 3 quarterly revenue by region north south east west" for i in pages}

    c.extract_stage.ocr = ImageOcr()
    c.extract_stage.s = replace(c.extract_stage.s, ocr_min_chars_per_page=50)
    rec = scanned(c, alice, "fig.pdf", make_pdf(["Figure 3 zq7"]))
    c.extract_stage.handle(payload(rec))
    texts = " ".join(ch["text"] for ch in artifact(c, rec)["chunks"])
    assert "zq7" in texts and "revenue" in texts  # caption kept, image text added


def test_extract_ocr_stops_at_its_time_budget(c, alice):
    # a long scan must not outlive the consumer's poll interval or STUCK_AFTER_S:
    # OCR stops at the budget and the file is indexed with what it has
    now = [1000.0]

    class SlowOcr:
        def __init__(self):
            self.asked = []
            self.timeouts = []

        def ocr(self, data, mime, pages, timeout_s=None):
            self.asked += list(pages)
            self.timeouts.append(timeout_s)
            now[0] += 4  # seconds per page
            return {i: f"scanned page {i} text" for i in pages}

    c.extract_stage.ocr = SlowOcr()
    c.extract_stage.clock = lambda: now[0]
    c.extract_stage.s = replace(c.extract_stage.s, ocr_budget_s=10)
    rec = scanned(c, alice, "scan.pdf", make_pdf(["", "", "", "", ""]))
    c.extract_stage.handle(payload(rec))
    assert c.extract_stage.ocr.asked == [0, 1, 2]  # started at 0s, 4s, 8s; 12s is past the budget
    assert c.extract_stage.ocr.timeouts == [10, 6, 2]  # each page may only use what's left of the budget
    assert c.repo.get(rec["file_id"]).status == FileStatus.EXTRACTED
    assert "scanned page 2 text" in " ".join(ch["text"] for ch in artifact(c, rec)["chunks"])


def test_extract_no_text_fails(c, alice):
    rec = scanned(c, alice, "blank.pdf", make_pdf([""]))
    c.extract_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.FAILED and r.reason == "no extractable text"


def test_extract_permanent_error_fails_file(c, alice):
    class Broken:
        def extract(self, data, mime, max_pages=None):
            raise PermanentError("password-protected PDF")

    c.extract_stage.extractor = Broken()
    rec = scanned(c, alice, "doc.pdf", make_pdf(["x y z"]))
    c.extract_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    assert r.status == FileStatus.FAILED and "password" in r.reason


def test_extract_too_many_pages(c, alice):
    class Many:
        def extract(self, data, mime, max_pages=None):
            return ExtractResult(pages=["p"] * (c.settings.max_pages + 1))

    c.extract_stage.extractor = Many()
    rec = scanned(c, alice, "a.txt", TEXT.encode())
    c.extract_stage.handle(payload(rec))
    assert "too many pages" in c.repo.get(rec["file_id"]).reason


# ------------------------------------------------------------------ index
def extracted(c, user, name, data):
    rec = scanned(c, user, name, data)
    c.extract_stage.handle(payload(rec))
    return rec


def test_index_writes_chunk_docs(c, alice):
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    assert c.repo.get(rec["file_id"]).status == FileStatus.INDEXED
    docs = [d for d in c.index.docs.values() if d["file_id"] == rec["file_id"]]
    assert len(docs) == len(artifact(c, rec)["chunks"]) > 1
    d = docs[0]
    assert d["owner_id"] == "alice" and d["tenant_id"] == "acme" and d["filename"] == "a.txt"
    assert len(d["embedding"]) == c.settings.embedding_dims
    assert set(c.index.docs) == {f"{rec['file_id']}:1:{i}" for i in range(len(docs))}


def test_index_rerun_is_idempotent(c, alice):
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    n = len(c.index.docs)
    c.repo.transition(rec["file_id"], [FileStatus.INDEXED], FileStatus.EXTRACTED)  # force re-run
    c.index_stage.handle(payload(rec))
    assert len(c.index.docs) == n


def test_delete_handler_purges_everything(c, alice):
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    c.uploads.delete(alice, rec["file_id"])
    msg = [m for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.deleted][0]
    c.index_stage.handle_deleted(msg.payload)
    c.index_stage.handle_deleted(msg.payload)  # idempotent
    assert c.index.docs == {}
    assert c.store.head(c.settings.clean_bucket, r.object_key) is None
    assert all(c.store.head(b, r.artifact_key) is None for b in (c.settings.artifacts_bucket, c.settings.clean_bucket))


def test_a_rejected_scan_is_counted_by_its_reason(c, alice):
    # infected uploads are a security signal (alerted on): the scan stage counts each rejection by reason
    from giodat import metrics
    before = metrics.SCAN_REJECTED.value(reason="malware")
    rec = upload(c, alice, "virus.txt", b"hello " + EICAR)
    c.scan_stage.handle(payload(rec))
    assert metrics.SCAN_REJECTED.value(reason="malware") == before + 1


def test_a_deletion_message_for_a_live_file_deletes_nothing(c, alice):
    # every stage worker may write the retry topics, and the retrier republishes into the topic a message names: a
    # forged deletion must not destroy anyone's file. Postgres, not the message, says what has ended (invariant 3)
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    forged = {"file_id": r.file_id, "scope": "file", "versions": [{"version": r.version, "key": r.object_key}]}
    c.index_stage.handle_deleted(forged)
    c.index_stage.handle_deleted({"file_id": r.file_id, "key": r.object_key})        # the old single-key form too
    assert c.store.head(c.settings.clean_bucket, r.object_key) is not None
    assert any(d["file_id"] == r.file_id for d in c.index.docs.values())
    assert c.repo.get(r.file_id).status == FileStatus.INDEXED


def test_a_version_deletion_for_a_live_version_deletes_nothing(c, alice):
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    r = c.repo.get(rec["file_id"])
    c.index_stage.handle_deleted({"file_id": r.file_id, "scope": "version",
                                  "versions": [{"version": r.version, "key": r.object_key}]})
    assert c.store.head(c.settings.clean_bucket, r.object_key) is not None
    assert any(d["file_id"] == r.file_id for d in c.index.docs.values())


def test_a_deletion_message_takes_its_storage_keys_from_postgres_not_from_the_message(c, alice):
    # a message naming a dead version of one file and another file's object must delete only the dead version's own
    rec = extracted(c, alice, "a.txt", TEXT.encode())
    c.index_stage.handle(payload(rec))
    victim = c.repo.get(rec["file_id"])
    other = extracted(c, alice, "b.txt", b"another file entirely, still live")
    c.index_stage.handle(payload(other))
    gone = c.repo.get(other["file_id"])
    c.uploads.delete(alice, gone.file_id)
    c.index_stage.handle_deleted({"file_id": gone.file_id, "scope": "file",
                                  "versions": [{"version": gone.version, "key": victim.object_key}]})
    assert c.store.head(c.settings.clean_bucket, victim.object_key) is not None    # not the key the message named
    assert c.store.head(c.settings.clean_bucket, gone.object_key) is None          # its own


def test_extract_skips_pages_whose_ocr_fails(c, alice):
    # a page that crashes or times out the OCR sandbox keeps its (empty) text; the rest is indexed
    class FlakyOcr:
        def ocr(self, data, mime, pages, timeout_s=None):
            if pages == [0]:
                raise PermanentError("ocr crashed (exit -9); likely resource limit")
            return {i: "scanned page text" for i in pages}

    c.extract_stage.ocr = FlakyOcr()
    rec = scanned(c, alice, "scan.pdf", make_pdf(["", ""]))
    c.extract_stage.handle(payload(rec))
    assert c.repo.get(rec["file_id"]).status == FileStatus.EXTRACTED
    assert "scanned page text" in " ".join(ch["text"] for ch in artifact(c, rec)["chunks"])


def test_index_stage_stops_the_worker_when_the_live_index_holds_another_models_vectors(c, alice):
    from giodat.embedding_check import EmbeddingCheck
    from giodat.pipeline import EmbeddingMismatch

    c.index_stage.check = EmbeddingCheck(c.index, c.embedder, ttl_s=0)  # re-read every message (a minute, live)
    rec = scanned(c, alice, "doc.txt", b"walrus migration notes")
    c.extract_stage.handle(payload(rec))
    c.index.model = "intfloat/multilingual-e5-small"  # e.g. `reindex --swap` ran with another embedder
    with pytest.raises(EmbeddingMismatch, match="reindex"):
        c.index_stage.handle(payload(rec))
    # not an Exception: StageRunner can't retry or commit it, the message is redelivered after the fix
    assert not issubclass(EmbeddingMismatch, Exception)
    assert c.repo.get(rec["file_id"]).status == FileStatus.EXTRACTED and not c.index.docs  # nothing mixed in
    c.index.model = "hashing"
    c.index_stage.handle(payload(rec))
    assert c.repo.get(rec["file_id"]).status == FileStatus.INDEXED


def test_index_embeds_a_huge_file_only_within_its_budget(c, alice):
    # a 25 MB text file is ~16,000 chunks: ~40 min on a CPU embedding service. Past the budget
    # the rest is indexed keyword-only, so the file finishes instead of being redelivered forever
    from giodat import metrics

    now = [1000.0]

    class SlowEmbedder:
        dims, model = c.embedder.dims, c.embedder.model

        def embed(self, texts, kind="document"):
            now[0] += 4  # seconds per batch
            return c.embedder.embed(texts, kind)

    words = " ".join(f"w{i}" for i in range(3000))  # 3000 words: 12 chunks of 300 words (overlap 50)
    rec = scanned(c, alice, "huge.txt", words.encode())
    c.extract_stage.handle(payload(rec))
    c.index_stage.embedder = SlowEmbedder()
    c.index_stage.clock = lambda: now[0]
    c.index_stage.BATCH = 2
    c.index_stage.s = replace(c.index_stage.s, embed_budget_s=10)
    before = metrics.INDEX_CHUNKS_UNEMBEDDED.value()
    c.index_stage.handle(payload(rec))

    assert c.repo.get(rec["file_id"]).status == FileStatus.INDEXED
    docs = [d for d in c.index.docs.values() if d["file_id"] == rec["file_id"]]
    embedded = [d["chunk_no"] for d in docs if "embedding" in d]
    assert sorted(embedded) == [0, 1, 2, 3, 4, 5]  # batches started at 0s, 4s, 8s; 12s is past the budget
    assert len(docs) > len(embedded)  # every chunk is still indexed for keyword search
    assert metrics.INDEX_CHUNKS_UNEMBEDDED.value() == before + len(docs) - len(embedded)
    filters = {"tenant_id": c.repo.get(rec["file_id"]).tenant_id, "principal": alice.user_id}
    tail = max(d["chunk_no"] for d in docs)
    assert any(h.source["chunk_no"] == tail for h in c.index.lexical("w2990", filters, 5))  # keyword finds the tail
    vector_hits = c.index.knn(c.embedder.embed(["w2990"], kind="query")[0], filters, 50)
    assert {h.source["chunk_no"] for h in vector_hits} == set(embedded)  # vector search skips the rest, like ES


# ------------------------------------------------------------------ reconciler: backlog vs lost
def stuck_file(c, user):
    rec = upload(c, user, "a.txt", b"waiting in the scan queue")  # uploaded; its message never handled
    c.relay.run_once()
    return c.repo.get(rec["file_id"])


def scanned_at(c, user, name, when):
    """Another file that the scan stage got through at `when` (the stage is making progress)."""
    rec = upload(c, user, name, name.encode() + b" other content")
    c.scan_stage.clock = lambda: when
    c.scan_stage.handle({"file_id": rec["file_id"]})
    return rec


def test_progressed_past_sees_a_stage_moving_files_on(c, alice):
    rec = stuck_file(c, alice)
    since = rec.updated_at
    assert not c.repo.progressed_past(FileStatus.UPLOADED, since)
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.run_once()  # a same-status re-publish isn't progress
    assert not c.repo.progressed_past(FileStatus.UPLOADED, since)
    scanned_at(c, alice, "b.txt", since + 5)
    assert c.repo.progressed_past(FileStatus.UPLOADED, since)
    assert not c.repo.progressed_past(FileStatus.UPLOADED, since + 5)  # strictly after
    assert not c.repo.progressed_past(FileStatus.SCANNED, since)  # nothing extracted


def test_a_re_send_at_a_later_stage_isnt_progress_past_an_earlier_one(c, alice):
    # the reconciler re-sends a file stuck at `scanned` (a same-status bump of updated_at): that's
    # not a file moving past `uploaded`, or a stalled scan stage would look busy (STATUS task)
    later = scanned_at(c, alice, "later.txt", 1000.0)  # entered `scanned` at 1000
    rec = c.repo.get(later["file_id"])
    assert rec.status == FileStatus.SCANNED
    c.repo.transition(rec.file_id, [FileStatus.SCANNED], FileStatus.SCANNED, version=rec.version,
                      updated_at=5000.0)  # what the reconciler's re-send does
    assert not c.repo.progressed_past(FileStatus.UPLOADED, 2000.0)  # nothing entered `scanned` after 2000
    assert c.repo.progressed_past(FileStatus.UPLOADED, 900.0)  # it did, at 1000


def test_reconciler_never_fails_files_waiting_in_a_backlog(c, alice):
    # a folder drop queues hours of work behind one slow stage (CPU embedding): files waiting in
    # the queue aren't lost, and must not be marked failed while the stage gets through them
    rec = stuck_file(c, alice)
    now = [rec.updated_at]
    c.reconciler.clock = lambda: now[0]
    for n in range(1, 8):  # far past max_stage_attempts rounds
        now[0] += c.settings.stuck_after_s + 1
        scanned_at(c, alice, f"other{n}.txt", now[0] - 10)  # the stage moved another file on meanwhile
        before = len([m for m in c.repo.fetch_outbox() if m.payload.get("file_id") == rec.file_id])
        assert c.reconciler.run_once()["backlog"] == 1  # only this file waits in `uploaded`
        resent = [m for m in c.repo.fetch_outbox() if m.payload.get("file_id") == rec.file_id]
        assert len(resent) == before + 1  # re-sent each round, in case it really was lost
        assert c.repo.get(rec.file_id).attempts == 0
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.UPLOADED and after.attempts == 0  # re-sent, never counted

    # the stage stops moving (dead worker, poison message): counting resumes, then the file fails
    for _ in range(c.settings.max_stage_attempts + 1):
        now[0] += c.settings.stuck_after_s + 1
        c.reconciler.run_once()
    assert c.repo.get(rec.file_id).status == FileStatus.FAILED


def test_a_file_that_fails_every_time_ends_failed_even_during_a_backlog(c, alice):
    # e.g. its bytes are gone (cancel raced verification) or ClamAV refuses it every time:
    # each round dead-letters it, and that counts, though the stage keeps moving other files
    from giodat.adapters.memory import MemoryConsumer

    rec = stuck_file(c, alice)
    c.store.delete(c.settings.untrusted_bucket, rec.object_key)
    scan = c.stage_runner("scan", consumer=MemoryConsumer(c.bus, [c.settings.topics.uploaded]),
                          retry_tiers=(), sleep=lambda s: None)  # no tiers: straight to the DLQ
    scan.run(max_messages=1)
    assert c.repo.get(rec.file_id).attempts == 1  # the dead letter counted
    now = [rec.updated_at]
    c.reconciler.clock = lambda: now[0]
    for n in range(c.settings.max_stage_attempts + 2):
        now[0] += c.settings.stuck_after_s + 1
        scanned_at(c, alice, f"other{n}.txt", now[0] - 10)  # a backlog: the stage keeps moving
        c.reconciler.run_once()
        c.relay.run_once()
        scan.run(max_messages=10)
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.FAILED and "stuck in uploaded" in after.reason
    assert [m["value"]["file_id"] for m in c.bus.messages(c.settings.topics.dlq)].count(rec.file_id) == \
        c.settings.max_stage_attempts  # dead-lettered max times, then failed: not forever


def test_a_file_the_scanner_refuses_as_too_large_is_rejected_at_once(c, alice):
    # MAX_FILE_BYTES above clamd's StreamMaxLength: a clear rejection, not retries until the DLQ
    from giodat.ports import ScanResult

    rec = upload(c, alice, "big.txt", b"text the scanner won't take")
    c.scan_stage.scanner.scan = lambda chunks: ScanResult(clean=False, too_large=True)
    c.scan_stage.handle(payload(rec))
    after = c.repo.get(rec["file_id"])
    assert after.status == FileStatus.REJECTED and after.reason_code == "too_large"


def test_a_failed_version_does_not_keep_its_bytes(c, alice):
    # dead versions don't count against the quota: keeping their bytes would make failing
    # uploads free, unlimited storage (e.g. broken PDFs that pass the scan, then fail extraction)
    from helpers import drain

    rec = upload(c, alice, "broken.pdf", b"%PDF-1.4 this is not really a pdf")
    drain(c)
    after = c.repo.get(rec["file_id"])
    assert after.status == FileStatus.FAILED and after.reason_code == "extraction_failed"
    assert c.store.head(c.settings.clean_bucket, after.object_key) is None  # purged by the deleter
    assert c.repo.reserved_bytes(alice.tenant_id) == 0


def test_a_file_failed_as_stuck_does_not_keep_its_bytes(c, alice):
    rec = stuck_file(c, alice)  # in `uploaded`, its bytes in the untrusted bucket
    t = rec.updated_at
    for _ in range(c.settings.max_stage_attempts + 1):  # the stage never moves: a stall
        t += c.settings.stuck_after_s + 1
        c.reconciler.clock = lambda t=t: t
        c.reconciler.run_once()
    assert c.repo.get(rec.file_id).status == FileStatus.FAILED
    c.bus.log.clear()  # only the reconciler's messages from here: the stuck scan stays lost
    c.relay.run_once()
    c.index_stage.handle_deleted(c.bus.messages(c.settings.topics.deleted)[-1])
    assert c.store.head(c.settings.untrusted_bucket, rec.object_key) is None


def test_extract_rejects_a_pdf_over_max_pages_without_extracting_it(c, alice):
    c.extract_stage.s = replace(c.extract_stage.s, max_pages=2)
    rec = scanned(c, alice, "long.pdf", make_pdf(["a b", "c d", "e f"]))
    c.extract_stage.handle(payload(rec))
    after = c.repo.get(rec["file_id"])
    assert after.status == FileStatus.FAILED and after.reason_code == "too_many_pages"
    assert after.reason == "too many pages (3)"


@pytest.mark.parametrize("stage", ["scan", "extract", "index"])
def test_a_stage_whose_version_is_failed_meanwhile_leaves_nothing_behind(c, alice, stage):
    # the reconciler fails the version (and purges it) while a slow handler still runs: the
    # handler's status change then loses, and it must remove what it just wrote
    from giodat.domain import ReasonCode

    rec = upload(c, alice, "slow.txt", b"slow handler text words")
    if stage in ("extract", "index"):
        c.scan_stage.handle(payload(rec))
    if stage == "index":
        c.extract_stage.handle(payload(rec))
    before = {"scan": FileStatus.UPLOADED, "extract": FileStatus.SCANNED, "index": FileStatus.EXTRACTED}[stage]
    target = {"scan": FileStatus.SCANNED, "extract": FileStatus.EXTRACTED, "index": FileStatus.INDEXED}[stage]
    real = c.repo.transition

    def failed_meanwhile(file_id, from_statuses, to_status, *a, **kw):
        if to_status == target:
            real(file_id, [before], FileStatus.FAILED, version=1, reason_code=ReasonCode.STUCK)
        return real(file_id, from_statuses, to_status, *a, **kw)

    c.repo.transition = failed_meanwhile
    getattr(c, f"{stage}_stage").handle(payload(rec))
    c.repo.transition = real
    v = c.repo.get(rec["file_id"])
    assert v.status == FileStatus.FAILED
    # each stage removes what it wrote itself (earlier stages' output goes with the purge message)
    if stage == "scan":
        assert c.store.head(c.settings.clean_bucket, v.object_key) is None
    elif stage == "extract":
        assert all(c.store.head(b, v.artifact_key) is None
                   for b in (c.settings.artifacts_bucket, c.settings.clean_bucket))
    else:
        assert not [d for d in c.index.docs.values() if d["file_id"] == rec["file_id"]]
