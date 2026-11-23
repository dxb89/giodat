import pytest
from helpers import init_body, sha, upload

from giodat.domain import Conflict, FileStatus, NotFound, QuotaExceeded, ValidationError

DATA = b"hello world " * 10  # 120 bytes, below the 1000-byte multipart threshold


def test_init_single_returns_size_pinned_post(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    assert resp["status"] == "pending"
    up = resp["upload"]
    assert up["type"] == "single" and up["method"] == "POST"
    rec = c.repo.get(resp["file_id"])
    assert up["fields"]["key"] == rec.object_key == f"acme/{resp['file_id']}/v1"  # server-built key
    assert up["fields"]["Content-Type"] == "text/plain"
    assert rec.owner_id == "alice" and rec.expires_at > rec.created_at


@pytest.mark.parametrize("payload,error", [
    (DATA + b"extra bytes", "EntityTooLarge"),
    (DATA[:-1], "EntityTooSmall"),
])
def test_post_policy_rejects_wrong_size_before_storing(c, alice, payload, error):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    with pytest.raises(ValueError, match=error):
        c.store.upload_post(resp["upload"], payload)
    assert c.store.head(c.settings.untrusted_bucket, c.repo.get(resp["file_id"]).object_key) is None


def test_post_policy_rejects_other_content_type(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    with pytest.raises(ValueError, match="Content-Type"):
        c.store.upload_post(resp["upload"], DATA, content_type="text/html")


def test_put_mode_still_available(settings, alice):
    from dataclasses import replace

    from giodat.bootstrap import Container
    c = Container(replace(settings, upload_method="put"), memory=True)
    up = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)["upload"]
    assert up["method"] == "PUT" and up["headers"]["Content-Type"] == "text/plain"


def test_multipart_wrong_part_sizes_rejected_and_aborted(c, alice):
    data = b"z" * 1500  # parts of 400: 400, 400, 400, 300
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    parts = resp["upload"]["parts"]
    c.store.upload_url(parts[0]["url"], b"z" * 400)
    c.store.upload_url(parts[1]["url"], b"z" * 5000)  # oversized part
    c.store.upload_url(parts[2]["url"], b"z" * 400)
    c.store.upload_url(parts[3]["url"], b"z" * 300)
    rec = c.repo.get(resp["file_id"])
    out = c.uploads.complete(alice, resp["file_id"])
    assert out["status"] == "rejected" and "part 2" in out["reason"]
    # nothing reaches the pipeline; the rejection's deletion message makes the deleter abort the parts
    assert [m.topic for m in c.repo.fetch_outbox()] == [c.settings.topics.deleted]
    from helpers import drain
    drain(c)
    assert rec.upload_id not in c.store.uploads


def test_multipart_wrong_last_part_rejected(c, alice):
    data = b"z" * 1500
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    for p in resp["upload"]["parts"]:
        c.store.upload_url(p["url"], b"z" * 400)  # last part should be 300
    assert "last part" in c.uploads.complete(alice, resp["file_id"])["reason"]


def test_init_multipart_presigns_every_part(c, alice):
    data = b"x" * 1500  # 4 parts of 400
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    up = resp["upload"]
    assert up["type"] == "multipart" and up["num_parts"] == 4
    assert [p["n"] for p in up["parts"]] == [1, 2, 3, 4]
    assert c.repo.get(resp["file_id"]).upload_id


@pytest.mark.memory_only  # inspects MemoryRepo internals
def test_idempotency_key_replays_same_file(c, alice):
    r1 = c.uploads.init_upload(alice, init_body("a.txt", DATA), "key-1")
    r2 = c.uploads.init_upload(alice, init_body("a.txt", DATA), "key-1")
    assert r1["file_id"] == r2["file_id"]
    assert len(c.repo.files) == 1


def test_idempotency_key_with_different_file_conflicts(c, alice):
    c.uploads.init_upload(alice, init_body("a.txt", DATA), "key-1")
    with pytest.raises(Conflict):
        c.uploads.init_upload(alice, init_body("a.txt", DATA + b"!"), "key-1")


def test_idempotency_key_is_scoped_per_user(c, alice, bob):
    r1 = c.uploads.init_upload(alice, init_body("a.txt", DATA), "same")
    r2 = c.uploads.init_upload(bob, init_body("a.txt", DATA), "same")
    assert r1["file_id"] != r2["file_id"]


def test_dedupe_same_owner_same_hash(c, alice):
    first = upload(c, alice, "a.txt", DATA)
    again = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)  # same name, same bytes
    assert again["deduplicated"] is True and again["file_id"] == first["file_id"]
    assert "upload" not in again


def test_the_same_contents_under_another_name_is_a_new_file(c, alice):
    # GLOSSARY "Duplicate": same name and same contents. A renamed copy (a signed contract, a
    # template) is meant as its own file; answering with the old name would hide it
    first = upload(c, alice, "contract-draft.txt", DATA)
    copy = c.uploads.init_upload(alice, init_body("contract-signed.txt", DATA), None)
    assert not copy.get("deduplicated") and copy["file_id"] != first["file_id"] and "upload" in copy


def test_dedupe_ignores_dead_files(c, alice):
    first = upload(c, alice, "a.txt", DATA)
    c.uploads.delete(alice, first["file_id"])
    again = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    assert again["file_id"] != first["file_id"] and again["status"] == "pending"


@pytest.mark.parametrize("ended", [FileStatus.FAILED, FileStatus.REJECTED, FileStatus.EXPIRED, FileStatus.DELETED])
def test_re_adding_a_file_whose_version_ended_starts_a_new_upload(c, alice, ended):
    # an ended version holds no bytes anyone can use: answering "duplicate" would leave the user with nothing
    first = upload(c, alice, "a.txt", DATA)
    c.repo.transition(first["file_id"], [FileStatus.UPLOADED], ended, version=1)
    again = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    assert not again.get("deduplicated") and again["file_id"] != first["file_id"] and "upload" in again


def test_quota_counts_pending_reservations(c, alice, bob):
    c.uploads.init_upload(alice, init_body("a.txt", b"a" * 4_000_000), None)
    with pytest.raises(QuotaExceeded):
        c.uploads.init_upload(bob, init_body("b.txt", b"b" * 2_000_000), None)  # same tenant


def test_validation_error_bubbles(c, alice):
    with pytest.raises(ValidationError):
        c.uploads.init_upload(alice, {"filename": "x.exe", "size": 1, "mime": "x", "sha256": "a" * 64}, None)


def test_complete_queues_verification_without_reading_the_object(c, alice):
    resp = upload(c, alice, "a.txt", DATA, verify=False)
    assert resp["status"] == "pending" and resp["verification"] == "queued"
    assert c.store.stream_reads == 0  # no hashing on the request path
    msgs = c.repo.fetch_outbox()
    assert [(m.topic, m.payload) for m in msgs] == [
        (c.settings.topics.s3_events, {"finalize": resp["file_id"], "version": 1})]

    # the finalizer worker consumes the request and does the expensive part
    c.finalizer.handle_message(msgs[0].payload)
    rec = c.repo.get(resp["file_id"])
    assert rec.status == FileStatus.UPLOADED and c.store.stream_reads == 1
    uploaded = [m for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.uploaded]
    assert uploaded[0].payload["sha256"] == sha(DATA)


def test_complete_before_bytes_uploaded(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    with pytest.raises(ValidationError) as exc:
        c.uploads.complete(alice, resp["file_id"])
    assert exc.value.code == "not_uploaded"
    assert c.repo.fetch_outbox() == []  # nothing queued


def test_complete_after_verification_is_a_noop(c, alice):
    resp = upload(c, alice, "a.txt", DATA)
    outbox_before = len(c.repo.fetch_outbox())
    again = c.uploads.complete(alice, resp["file_id"])
    assert again["status"] == "uploaded" and "verification" not in again
    assert len(c.repo.fetch_outbox()) == outbox_before


def test_signed_checksum_fast_path(settings, alice):
    from dataclasses import replace

    from giodat.bootstrap import Container
    c = Container(replace(settings, s3_sign_checksum=True), memory=True)
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    assert resp["upload"]["fields"]["x-amz-checksum-sha256"]  # signed into the policy

    tampered = DATA[:-1] + b"!"  # same size, different bytes
    with pytest.raises(ValueError, match="BadDigest"):  # wrong bytes never land
        c.store.upload_post(resp["upload"], tampered)

    c.store.upload_post(resp["upload"], DATA)
    c.uploads.complete(alice, resp["file_id"])
    rec = c.finalizer.finalize(resp["file_id"])
    assert rec is not None and rec.status == FileStatus.UPLOADED
    assert c.store.stream_reads == 0  # verified with a HEAD only


def test_multipart_complete_assembles_parts(c, alice):
    data = bytes(range(256)) * 6  # 1536 bytes -> 4 parts
    resp = upload(c, alice, "big.txt", data)
    assert resp["status"] == "uploaded"
    key = c.repo.get(resp["file_id"]).object_key
    assert c.store.get_bytes(c.settings.untrusted_bucket, key) == data


def test_multipart_complete_retried_before_verification(c, alice):
    # the first complete assembled the parts but its response was lost; the
    # client retries while the file is still pending (the finalizer hasn't run)
    data = bytes(range(256)) * 6  # 1536 bytes -> 4 parts
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    size = resp["upload"]["part_size"]
    for p in resp["upload"]["parts"]:
        c.store.upload_url(p["url"], data[(p["n"] - 1) * size:p["n"] * size])
    first = c.uploads.complete(alice, resp["file_id"])
    again = c.uploads.complete(alice, resp["file_id"])
    assert first["verification"] == again["verification"] == "queued"
    c.finalizer.finalize(resp["file_id"], 1)
    assert c.repo.get(resp["file_id"]).status == FileStatus.UPLOADED


def test_multipart_missing_parts_reported_and_resumable(c, alice):
    data = b"y" * 1500
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    parts = resp["upload"]["parts"]
    c.store.upload_url(parts[0]["url"], data[:400])
    c.store.upload_url(parts[2]["url"], data[800:1200])
    with pytest.raises(ValidationError) as exc:
        c.uploads.complete(alice, resp["file_id"])
    assert exc.value.code == "incomplete_upload" and "[2, 4]" in str(exc.value)

    status = c.uploads.status(alice, resp["file_id"])
    assert status["uploaded_parts"] == [1, 3]
    assert [p["n"] for p in status["upload"]["parts"]] == [2, 4]  # only missing parts re-signed
    for p in status["upload"]["parts"]:
        n = p["n"]
        c.store.upload_url(p["url"], data[(n - 1) * 400:n * 400])
    assert c.uploads.complete(alice, resp["file_id"])["verification"] == "queued"
    rec = c.finalizer.finalize(resp["file_id"])
    assert rec is not None and rec.status == FileStatus.UPLOADED


def test_other_users_and_tenants_get_404(c, alice, bob, mallory):
    resp = upload(c, alice, "a.txt", DATA)
    for intruder in (bob, mallory):
        with pytest.raises(NotFound):
            c.uploads.status(intruder, resp["file_id"])
        with pytest.raises(NotFound):
            c.uploads.delete(intruder, resp["file_id"])
    with pytest.raises(NotFound):
        c.uploads.status(alice, "f" * 32)


def test_download_defaults_to_current_version(c, alice):
    resp = upload(c, alice, "a.txt", DATA)
    with pytest.raises(Conflict):  # nothing indexed yet
        c.uploads.download_url(alice, resp["file_id"])
    c.repo.transition(resp["file_id"], [FileStatus.UPLOADED], FileStatus.SCANNED)
    body = c.uploads.download_url(alice, resp["file_id"], version=1)  # owner may fetch a scanned version
    url = body["url"]
    assert url.startswith(f"memory-download://{c.settings.clean_bucket}/")  # download origin
    assert "response-content-disposition=attachment" in url
    assert "text%2Fplain" in url and body["filename"] == "a.txt" and body["version"] == 1


def test_delete_writes_outbox_and_is_idempotent(c, alice):
    resp = upload(c, alice, "a.txt", DATA)
    assert c.uploads.delete(alice, resp["file_id"])["status"] == "deleted"
    assert c.uploads.delete(alice, resp["file_id"])["status"] == "deleted"
    topics = [m.topic for m in c.repo.fetch_outbox()]
    assert topics.count(c.settings.topics.deleted) == 1


@pytest.mark.memory_only  # inspects MemoryRepo internals
def test_quota_is_enforced_atomically_in_create(c, alice):
    """Even if the unlocked pre-check passes (race), create() must refuse."""
    from giodat.domain import FileRecord
    c.repo.reserved_bytes = lambda tenant: 0  # simulate a stale pre-check
    c.uploads.init_upload(alice, init_body("a.txt", b"a" * 4_000_000), None)
    with pytest.raises(QuotaExceeded):
        c.uploads.init_upload(alice, init_body("b.txt", b"b" * 2_000_000), None)
    assert len(c.repo.files) == 1
    assert isinstance(next(iter(c.repo.files.values())), FileRecord)


def test_quota_failure_aborts_multipart(c, alice):
    c.repo.reserved_bytes = lambda tenant: 0
    first = c.uploads.init_upload(alice, init_body("a.txt", b"a" * 4_500_000), None)
    with pytest.raises(QuotaExceeded):
        c.uploads.init_upload(alice, init_body("big.txt", b"b" * 1_000_000), None)  # multipart
    # only the first (legitimate) multipart upload remains; the rejected one was aborted
    assert [u["key"] for u in c.store.uploads.values()] == [c.repo.get(first["file_id"]).object_key]
