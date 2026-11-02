"""Re-adding a file whose upload never finished resumes it (it used to be
reported as "already uploaded" while it had no bytes, then expire)."""
from helpers import drain, init_body, upload

from searchsvc.domain import FileStatus, User

ALICE = User("alice", "acme", email="alice@acme.com")
BOB = User("bob", "acme", email="bob@acme.com")


def _put(c, resp, data):
    up = resp["upload"]
    if up["type"] == "single" and up["method"] == "POST":
        c.store.upload_post(up, data)
    elif up["type"] == "single":
        c.store.upload_url(up["url"], data)
    else:
        size = up["part_size"]
        for part in up["parts"]:
            n = part["n"]
            c.store.upload_url(part["url"], data[(n - 1) * size:n * size])


def test_readding_an_unfinished_upload_resumes_it(c):
    data = b"bytes that never left the closed tab"
    first = c.uploads.init_upload(ALICE, init_body("notes.txt", data), "tab-1")
    again = c.uploads.init_upload(ALICE, init_body("notes.txt", data), "tab-2")  # new tab, new key

    assert again["file_id"] == first["file_id"]
    assert not again.get("deduplicated")  # it was never uploaded: not a duplicate
    assert again["status"] == "pending" and again["upload"]  # fresh instructions to send the bytes
    _put(c, again, data)
    c.uploads.complete(ALICE, again["file_id"])
    drain(c)
    assert c.repo.get(again["file_id"]).status == FileStatus.INDEXED
    actions = [e.action for e in c.repo.list_audit(ALICE.tenant_id, file_id=first["file_id"])]
    assert actions.count("file.upload_started") == 1 and actions.count("file.upload_resumed") == 1


def test_multipart_resume_only_asks_for_missing_parts(c):
    data = b"m" * 1500  # 4 parts of 400
    first = c.uploads.init_upload(ALICE, init_body("big.txt", data), None)
    c.store.upload_url(first["upload"]["parts"][0]["url"], data[:400])
    c.store.upload_url(first["upload"]["parts"][1]["url"], data[400:800])

    again = c.uploads.init_upload(ALICE, init_body("big.txt", data), None)
    assert again["file_id"] == first["file_id"]
    assert again["uploaded_parts"] == [1, 2]
    assert [p["n"] for p in again["upload"]["parts"]] == [3, 4]
    _put(c, again, data)
    c.uploads.complete(ALICE, again["file_id"])
    drain(c)
    assert c.repo.get(again["file_id"]).status == FileStatus.INDEXED


def test_finished_uploads_are_still_duplicates(c):
    data = b"already processed"
    fid = upload(c, ALICE, "done.txt", data)["file_id"]
    drain(c)
    again = c.uploads.init_upload(ALICE, init_body("done-copy.txt", data), None)
    assert again["file_id"] == fid and again["deduplicated"]


def test_pending_upload_is_never_reported_as_duplicate(c):
    data = b"pending under another name"
    first = c.uploads.init_upload(ALICE, init_body("old-name.txt", data), None)
    # different name: a new file (the abandoned one expires on its own)
    other = c.uploads.init_upload(ALICE, init_body("new-name.txt", data), None)
    assert other["file_id"] != first["file_id"]
    assert not other.get("deduplicated") and other["upload"]


def test_someone_elses_pending_upload_is_not_resumed(c):
    for u in (ALICE, BOB):
        c.identity.resolve(u)
    data = b"same content, different person"
    bobs = c.uploads.init_upload(BOB, init_body("shared.txt", data), None)
    alices = c.uploads.init_upload(ALICE, init_body("shared.txt", data), None)
    assert alices["file_id"] != bobs["file_id"]


def test_upload_close_to_expiry_starts_over(c):
    data = b"about to expire"
    first = c.uploads.init_upload(ALICE, init_body("late.txt", data), None)
    rec = c.repo.get(first["file_id"])
    c.uploads.clock = lambda: rec.expires_at - 60  # reconciler will expire it within a minute
    again = c.uploads.init_upload(ALICE, init_body("late.txt", data), None)
    assert again["file_id"] != first["file_id"] and again["upload"]
