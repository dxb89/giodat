"""Ending a version (GLOSSARY "End"): every outcome, from every status it can leave.

A dead version's bytes don't outlive it (invariant 6): the cleanup rides the ending's own
transaction. The one exception is content the scan refused after verification, which is kept
in the quarantine for inspection.
"""
import pytest
from helpers import drain, init_body, upload

from giodat.domain import FileRecord, FileStatus, ReasonCode
from giodat.ending import end_file, end_version

DATA = b"contents that end in some way " * 3
BUCKETS = ("untrusted_bucket", "clean_bucket", "quarantine_bucket")


def where(c, rec: FileRecord) -> set[str]:
    """The buckets holding this version's bytes."""
    return {b for b in BUCKETS if c.store.head(getattr(c.settings, b), rec.object_key) is not None}


def deletions(c, file_id: str) -> list[tuple[str, list[int]]]:
    return [(m.payload["scope"], [v["version"] for v in m.payload["versions"]])
            for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.deleted and m.key == file_id]


def pending(c, user) -> FileRecord:
    resp = upload(c, user, "a.txt", DATA, complete=False)
    return c.repo.get(resp["file_id"])


def uploaded(c, user) -> FileRecord:
    rec = upload(c, user, "a.txt", DATA)  # verified; its scan message not handled yet
    return c.repo.get(rec["file_id"])


def end(c, rec, from_status, outcome) -> bool:
    return end_version(c.repo, c.settings, rec, [from_status], outcome,
                       reason="test", reason_code="test", now=1.0, store=c.store)


@pytest.mark.parametrize("outcome", [FileStatus.REJECTED, FileStatus.EXPIRED, FileStatus.FAILED, FileStatus.DELETED])
def test_a_version_ended_before_verification_leaves_no_bytes(c, alice, outcome):
    rec = pending(c, alice)
    assert where(c, rec) == {"untrusted_bucket"}
    assert end(c, rec, FileStatus.PENDING, outcome)
    assert c.repo.get(rec.file_id, rec.version).status == outcome
    assert deletions(c, rec.file_id) == [("version", [rec.version])]  # in the same transaction
    drain(c)
    assert where(c, rec) == set()


def test_content_the_scan_refused_is_kept_in_the_quarantine(c, alice):
    rec = uploaded(c, alice)
    assert end(c, rec, FileStatus.UPLOADED, FileStatus.REJECTED)
    assert deletions(c, rec.file_id) == []  # kept for inspection; the quarantine expires it
    drain(c)
    assert where(c, rec) == {"quarantine_bucket"}


@pytest.mark.parametrize("outcome", [FileStatus.FAILED, FileStatus.DELETED])
def test_a_version_ended_after_verification_leaves_no_bytes(c, alice, outcome):
    rec = uploaded(c, alice)
    assert end(c, rec, FileStatus.UPLOADED, outcome)
    assert deletions(c, rec.file_id) == [("version", [rec.version])]
    drain(c)
    assert where(c, rec) == set()


def test_a_pruned_version_leaves_no_bytes_and_the_current_one_stays(c, alice):
    first = upload(c, alice, "a.txt", DATA)
    drain(c)
    old = c.repo.get(first["file_id"], 1)
    resp = c.uploads.new_version(alice, old.file_id, init_body("a.txt", b"the second version"), None, None)
    c.store.upload_post(resp["upload"], b"the second version")
    c.uploads.complete(alice, old.file_id)
    drain(c)
    new = c.repo.get(old.file_id, 2)
    assert c.repo.get(old.file_id).current_version == 2 and "clean_bucket" in where(c, old)
    assert end(c, old, FileStatus.INDEXED, FileStatus.DELETED)
    drain(c)
    assert where(c, old) == set() and "clean_bucket" in where(c, new)


def test_a_lost_transition_ends_nothing_and_sends_nothing(c, alice):
    rec = pending(c, alice)
    assert not end(c, rec, FileStatus.UPLOADED, FileStatus.FAILED)  # it's pending, not uploaded
    assert c.repo.get(rec.file_id, rec.version).status == FileStatus.PENDING
    assert deletions(c, rec.file_id) == [] and where(c, rec) == {"untrusted_bucket"}


def test_only_endings_end_a_version(c, alice):
    rec = pending(c, alice)
    with pytest.raises(ValueError, match="not an ending"):
        end(c, rec, FileStatus.PENDING, FileStatus.UPLOADED)


def test_a_rejection_must_say_whether_the_content_was_verified(c, alice):
    # pending (delete it) and uploaded (keep it for inspection) can't be one rule: refuse the mix
    rec = pending(c, alice)
    with pytest.raises(ValueError, match="verified"):
        end_version(c.repo, c.settings, rec, [FileStatus.PENDING, FileStatus.UPLOADED],
                    FileStatus.REJECTED, reason="test", reason_code="test", now=1.0, store=c.store)


def test_ending_a_whole_file_leaves_no_bytes_of_any_version(c, alice):
    rec = upload(c, alice, "a.txt", DATA)
    drain(c)
    first = c.repo.get(rec["file_id"], 1)
    assert where(c, first)
    assert end_file(c.repo, c.settings, first.file_id, c.repo.list_versions(first.file_id),
                    reason="test", reason_code=ReasonCode.DELETED)
    assert deletions(c, first.file_id) == [("file", [1])]
    drain(c)
    assert where(c, first) == set() and c.repo.get(first.file_id).deleted
    # once only
    assert not end_file(c.repo, c.settings, first.file_id, [], reason="again", reason_code=ReasonCode.DELETED)


def scanned(c, user) -> FileRecord:
    rec = uploaded(c, user)
    c.scan_stage.handle({"file_id": rec.file_id, "version": rec.version})
    return c.repo.get(rec.file_id, rec.version)


def extracted(c, user) -> FileRecord:
    rec = scanned(c, user)
    c.extract_stage.handle({"file_id": rec.file_id, "version": rec.version})
    return c.repo.get(rec.file_id, rec.version)


@pytest.mark.parametrize("reach,status", [(scanned, FileStatus.SCANNED), (extracted, FileStatus.EXTRACTED)],
                         ids=["scanned", "extracted"])
def test_a_version_failed_mid_pipeline_leaves_no_bytes_or_artifact(c, alice, reach, status):
    # where the stages and the reconciler fail versions: its clean copy (and artifact) must go too
    rec = reach(c, alice)
    assert rec.status == status and "clean_bucket" in where(c, rec)
    assert end(c, rec, rec.status, FileStatus.FAILED)
    drain(c)
    assert where(c, rec) == set()
    assert all(c.store.head(b, rec.artifact_key) is None
               for b in (c.settings.clean_bucket, c.settings.artifacts_bucket))


@pytest.mark.parametrize("dead", [FileStatus.REJECTED, FileStatus.FAILED])
def test_deleting_an_ended_version_removes_what_is_left_of_it(c, alice, dead):
    # an owner may delete a rejected or failed version: that ends what's left of it, a quarantined
    # copy included (a delete takes the user's data everywhere; inspection doesn't outrank it)
    rec = uploaded(c, alice)
    assert end(c, rec, FileStatus.UPLOADED, dead)
    drain(c)
    assert where(c, rec) == ({"quarantine_bucket"} if dead == FileStatus.REJECTED else set())
    assert end(c, rec, dead, FileStatus.DELETED)
    drain(c)
    assert where(c, rec) == set()


def test_purging_the_owner_removes_a_quarantined_copy_too(c, alice):
    c.identity.resolve(alice)
    kept = uploaded(c, alice)
    assert end(c, kept, FileStatus.UPLOADED, FileStatus.REJECTED)
    gone = upload(c, alice, "b.txt", b"another file, ready and searchable")
    drain(c)
    assert where(c, kept) == {"quarantine_bucket"}
    c.admin.purge_user(alice.user_id)
    drain(c)                                                  # the purge job, then the deleter
    assert where(c, kept) == set()
    assert where(c, c.repo.get(gone["file_id"], 1)) == set()


def test_the_owner_deleting_the_file_removes_a_quarantined_copy_too(c, alice):
    # the user's own delete, through the API's path: every version goes, a quarantined one included
    rec = upload(c, alice, "a.txt", DATA)
    drain(c)
    first = c.repo.get(rec["file_id"], 1)
    resp = c.uploads.new_version(alice, first.file_id, init_body("a.txt", b"a second version, refused"), None, None)
    c.store.upload_post(resp["upload"], b"a second version, refused")
    c.uploads.complete(alice, first.file_id)
    c.finalizer.finalize(first.file_id, 2)
    refused = c.repo.get(first.file_id, 2)
    assert end(c, refused, FileStatus.UPLOADED, FileStatus.REJECTED)
    drain(c)
    assert where(c, refused) == {"quarantine_bucket"} and "clean_bucket" in where(c, first)
    c.uploads.delete(alice, first.file_id)
    drain(c)
    assert where(c, refused) == set() and where(c, first) == set()
