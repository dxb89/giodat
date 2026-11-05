"""File listing, batch status, cancel, reason codes."""
import pytest
from helpers import drain, init_body, make_pdf, upload

from searchsvc.adapters.memory import EICAR
from searchsvc.domain import Conflict, FileStatus, Forbidden, NotFound, ReasonCode, User, ValidationError
from searchsvc.ending import end_version

ALICE = User("alice", "acme", email="alice@acme.com")
BOB = User("bob", "acme", email="bob@acme.com")
EVE = User("eve", "evilcorp")


def setup(c):
    for u in (ALICE, BOB, EVE):
        c.identity.resolve(u)
    ids = {}
    ids["ready"] = upload(c, ALICE, "b-ready.txt", b"ready file text")["file_id"]
    ids["virus"] = upload(c, ALICE, "c-virus.txt", b"bad " + EICAR)["file_id"]
    drain(c)
    resp = c.uploads.init_upload(ALICE, init_body("a-pending.txt", b"pending bytes"), None)
    ids["pending"] = resp["file_id"]
    ids["bobs"] = upload(c, BOB, "d-bobs.txt", b"bob shares this")["file_id"]
    drain(c)
    c.sharing.share(BOB, ids["bobs"], {"email": "alice@acme.com", "role": "editor"})
    ids["eve"] = upload(c, EVE, "e.txt", b"other tenant")["file_id"]
    return ids


def names(page):
    return [f["filename"] for f in page["files"]]


def by_status(c, status):
    return names(c.uploads.list_files(ALICE, scope="mine", status=status, sort="name"))


# ------------------------------------------------------------------ listing
def test_scopes(c):
    setup(c)
    assert sorted(names(c.uploads.list_files(ALICE, scope="mine"))) == ["a-pending.txt", "b-ready.txt", "c-virus.txt"]
    shared = c.uploads.list_files(ALICE, scope="shared")["files"]
    assert [(f["filename"], f["role"], f["owner_id"]) for f in shared] == [("d-bobs.txt", "editor", "bob")]
    assert len(c.uploads.list_files(ALICE)["files"]) == 4
    assert names(c.uploads.list_files(EVE)) == ["e.txt"]  # tenant isolation


def test_status_groups_and_reason_codes(c):
    setup(c)
    by = lambda st: names(c.uploads.list_files(ALICE, scope="mine", status=st, sort="name"))  # noqa: E731
    assert by("processing") == ["a-pending.txt"]
    assert by("ready") == ["b-ready.txt"]
    failed = c.uploads.list_files(ALICE, status="failed")["files"]
    assert [(f["filename"], f["reason_code"]) for f in failed] == [("c-virus.txt", ReasonCode.MALWARE)]


def test_a_file_with_a_current_version_stays_ready_while_a_new_one_is_processing(c):
    # GLOSSARY "Ready": a file is ready while it has a current version, whatever its newer versions do
    setup(c)
    fid = c.uploads.list_files(ALICE, scope="mine", status="ready")["files"][0]["file_id"]
    c.uploads.new_version(ALICE, fid, init_body("b-ready.txt", b"a second version, waiting"), None, None)
    assert by_status(c, "ready") == ["b-ready.txt"]
    assert by_status(c, "processing") == ["a-pending.txt"]  # only files with nothing usable yet


@pytest.mark.parametrize("outcome,code", [(FileStatus.REJECTED, ReasonCode.MALWARE),
                                          (FileStatus.FAILED, ReasonCode.STUCK),
                                          (FileStatus.EXPIRED, ReasonCode.EXPIRED)],
                         ids=["rejected", "failed", "expired"])
def test_a_file_with_a_current_version_stays_ready_after_a_new_one_ended(c, outcome, code):
    # ... and the row still shows the newer version's state (the web app shows "v2 failed")
    setup(c)
    fid = c.uploads.list_files(ALICE, scope="mine", status="ready")["files"][0]["file_id"]
    resp = c.uploads.new_version(ALICE, fid, init_body("b-ready.txt", b"a second version"), None, None)
    end_version(c.repo, c.settings, c.repo.get(fid, resp["version"]), [FileStatus.PENDING], outcome,
                reason="test", reason_code=code, now=1.0)
    row = next(f for f in c.uploads.list_files(ALICE, scope="mine")["files"] if f["file_id"] == fid)
    assert (row["version"], row["status"], row["current_version"]) == (2, outcome.value, 1)
    assert by_status(c, "ready") == ["b-ready.txt"]
    assert by_status(c, "failed") == ["c-virus.txt"]  # only files with nothing usable


def test_a_file_with_nothing_usable_is_failed_even_after_its_last_version_was_canceled(c):
    # v1 failed, v2 was canceled: no current version, and the latest is "deleted". The file has
    # nothing usable, so it belongs with the failed ones (it used to match no group at all)
    setup(c)
    fid = c.uploads.init_upload(ALICE, init_body("e-broken.txt", b"never made it"), None)["file_id"]
    end_version(c.repo, c.settings, c.repo.get(fid, 1), [FileStatus.PENDING], FileStatus.FAILED,
                reason="test", reason_code=ReasonCode.STUCK, now=1.0)
    c.uploads.new_version(ALICE, fid, init_body("e-broken.txt", b"another try"), None, None)
    c.uploads.cancel(ALICE, fid)
    assert c.repo.get(fid).status == FileStatus.DELETED and c.repo.get(fid).current_version is None
    assert by_status(c, "failed") == ["c-virus.txt", "e-broken.txt"]


def test_sort_search_and_pagination(c):
    setup(c)
    assert names(c.uploads.list_files(ALICE, sort="name")) == ["a-pending.txt", "b-ready.txt", "c-virus.txt",
                                                               "d-bobs.txt"]
    assert names(c.uploads.list_files(ALICE, q="READY")) == ["b-ready.txt"]
    seen = []
    cursor = None
    for _ in range(5):
        page = c.uploads.list_files(ALICE, sort="name", limit=3, cursor=cursor)
        seen += names(page)
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == ["a-pending.txt", "b-ready.txt", "c-virus.txt", "d-bobs.txt"]
    newest_first = c.uploads.list_files(ALICE, limit=2)
    rest = c.uploads.list_files(ALICE, limit=10, cursor=newest_first["next_cursor"])
    assert len(names(newest_first) + names(rest)) == 4 and not set(names(newest_first)) & set(names(rest))


@pytest.mark.parametrize("kw", [{"scope": "everyone"}, {"status": "weird"}, {"sort": "size"}, {"cursor": "!!"}])
def test_listing_validation(c, kw):
    with pytest.raises(ValidationError):
        c.uploads.list_files(ALICE, **kw)


def test_cursor_from_other_sort_rejected(c):
    setup(c)
    cur = c.uploads.list_files(ALICE, sort="name", limit=1)["next_cursor"]
    with pytest.raises(ValidationError):
        c.uploads.list_files(ALICE, sort="updated", cursor=cur)


def test_deleted_files_not_listed(c):
    ids = setup(c)
    c.uploads.delete(ALICE, ids["ready"])
    assert "b-ready.txt" not in names(c.uploads.list_files(ALICE))


# ------------------------------------------------------------------ batch status
def test_batch_status(c):
    ids = setup(c)
    out = c.uploads.batch_status(ALICE, [ids["ready"], ids["pending"], ids["bobs"], ids["eve"], "f" * 32])
    by_id = {f["file_id"]: f for f in out["files"]}
    assert by_id[ids["ready"]]["status"] == "indexed"
    assert by_id[ids["pending"]]["status"] == "pending" and "upload" not in by_id[ids["pending"]]
    assert by_id[ids["bobs"]]["role"] == "editor"
    assert sorted(out["missing"]) == sorted([ids["eve"], "f" * 32])  # never reveals other tenants' files
    with pytest.raises(ValidationError):
        c.uploads.batch_status(ALICE, [f"{i:032x}" for i in range(101)])
    c.uploads.delete(ALICE, ids["ready"])
    assert c.uploads.batch_status(ALICE, [ids["ready"]]) == {"files": [], "missing": [ids["ready"]]}


# ------------------------------------------------------------------ cancel
def test_cancel_new_file_releases_quota(c):
    ids = setup(c)
    before = c.repo.reserved_bytes("acme")
    out = c.uploads.cancel(ALICE, ids["pending"])
    assert out["status"] == "canceled"
    assert c.repo.reserved_bytes("acme") == before - len(b"pending bytes")
    rec = c.repo.get(ids["pending"])
    assert rec.deleted and rec.reason_code == ReasonCode.CANCELED
    assert "a-pending.txt" not in names(c.uploads.list_files(ALICE))


def test_cancel_multipart_aborts_parts(c):
    setup(c)
    data = b"m" * 1500
    resp = c.uploads.init_upload(ALICE, init_body("big.txt", data), None)
    c.store.upload_url(resp["upload"]["parts"][0]["url"], data[:400])
    upload_id = c.repo.get(resp["file_id"]).upload_id
    c.uploads.cancel(ALICE, resp["file_id"])
    drain(c)  # the deleter aborts it: the cancel's deletion message carries the upload id
    assert upload_id not in c.store.uploads


def test_cancel_new_version_keeps_current(c):
    ids = setup(c)
    v2 = c.uploads.new_version(BOB, ids["bobs"], init_body("d-bobs.txt", b"bob v2 text"), None, None)
    with pytest.raises(Forbidden):
        c.uploads.cancel(ALICE, ids["bobs"])  # alice (editor) isn't the uploader
    c.uploads.cancel(BOB, ids["bobs"])
    latest = c.repo.get(ids["bobs"], v2["version"])
    assert latest.status == FileStatus.DELETED and latest.reason_code == ReasonCode.CANCELED
    assert c.repo.get(ids["bobs"]).current_version == 1


def test_cannot_cancel_completed(c):
    ids = setup(c)
    with pytest.raises(Conflict):
        c.uploads.cancel(ALICE, ids["ready"])
    with pytest.raises(NotFound):
        c.uploads.cancel(EVE, ids["ready"])


# ------------------------------------------------------------------ reason codes everywhere
def test_reason_codes_across_pipeline(c):
    c.identity.resolve(ALICE)
    fake = upload(c, ALICE, "fake.pdf", b"plain text pretending to be a pdf")["file_id"]
    blank = upload(c, ALICE, "blank.pdf", make_pdf([""]))["file_id"]
    drain(c)
    assert c.repo.get(fake).reason_code == ReasonCode.TYPE_MISMATCH
    assert c.repo.get(blank).reason_code == ReasonCode.NO_TEXT
    resp = c.uploads.init_upload(ALICE, init_body("late.txt", b"never sent"), None)
    rec = c.repo.get(resp["file_id"])
    c.finalizer.clock = lambda: rec.expires_at + 1
    c.finalizer.finalize(rec.file_id)
    assert c.repo.get(rec.file_id).reason_code == ReasonCode.EXPIRED
    assert set(ReasonCode.ALL) >= {ReasonCode.MALWARE, ReasonCode.NO_TEXT, ReasonCode.CANCELED}


def test_cancel_that_loses_the_race_with_verification_keeps_the_version(c):
    # the status check passes, then verification finishes before cancel's own transition:
    # the version is in the pipeline, so its bytes must stay and the client must hear 409
    ids = setup(c)
    v2 = c.uploads.new_version(BOB, ids["bobs"], init_body("d-bobs.txt", b"bob v2 text"), None, None)
    c.store.upload_post(v2["upload"], b"bob v2 text")
    c.uploads.complete(BOB, ids["bobs"])
    real_require = c.uploads._require

    def require_then_verify(user, file_id, **kw):
        role_rec = real_require(user, file_id, **kw)  # still pending here...
        c.finalizer.finalize(file_id, v2["version"])  # ...verified right after
        return role_rec

    c.uploads._require = require_then_verify
    with pytest.raises(Conflict) as err:
        c.uploads.cancel(BOB, ids["bobs"])
    assert err.value.code == "not_pending"
    rec = c.repo.get(ids["bobs"], v2["version"])
    assert rec.status == FileStatus.UPLOADED
    assert c.store.head(c.settings.untrusted_bucket, rec.object_key) is not None  # bytes kept for the scan


def test_complete_after_the_storage_event_already_rejected_the_upload(c):
    # complete reads "pending", then the storage event's finalizer rejects (checksum) and deletes
    # the object: the answer is the rejection, not "not uploaded yet" (seen in make e2e)
    setup(c)
    data = b"actual bytes"
    body = init_body("race.txt", data)
    body["sha256"] = __import__("hashlib").sha256(b"actual byteZ").hexdigest()  # same size, other bytes
    resp = c.uploads.init_upload(ALICE, body, None)
    c.store.upload_post(resp["upload"], data)
    real_require = c.uploads._require

    def require_then_event(user, file_id, **kw):
        out = real_require(user, file_id, **kw)  # still pending here...
        c.finalizer.finalize(file_id, 1)  # ...then the event path rejects it and deletes the object
        return out

    c.uploads._require = require_then_event
    out = c.uploads.complete(ALICE, resp["file_id"])
    assert out["status"] == "rejected" and out["reason_code"] == "checksum_mismatch"
