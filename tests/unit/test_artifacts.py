"""A version's artifact (its extracted text, `artifacts/<key>/chunks.json`) in its own bucket (ADR 70), so the extract
worker, which opens hostile files, no longer needs to write the bucket users download from.

Step 2 of the move (step 1, released, wrote both buckets): an artifact is written to the artifacts bucket only, and
the extract stage never writes or deletes in the clean bucket (step 3 takes its key's right to); reads still fall
back to the clean bucket, and endings still delete both, until the old artifacts are moved (`admin move-artifacts`)
and step 3 drops the fallback."""
import pytest
from helpers import drain, init_body, upload

from giodat import artifacts
from giodat.domain import FileStatus, User

ALICE = User("alice", "acme", email="alice@acme.com")
TEXT = b"the kraken migration plan: shards, replicas and a rollback"


def artifact_in(c, rec) -> set[str]:
    return {b for b in ("artifacts_bucket", "clean_bucket")
            if c.store.head(getattr(c.settings, b), rec.artifact_key) is not None}


def extracted(c):
    c.identity.resolve(ALICE)
    rec = c.repo.get(upload(c, ALICE, "plan.txt", TEXT)["file_id"])
    c.scan_stage.handle({"file_id": rec.file_id, "version": rec.version})
    c.extract_stage.handle({"file_id": rec.file_id, "version": rec.version})
    return c.repo.get(rec.file_id, rec.version)


def written_by_an_earlier_release(c, rec):
    """Its artifact only where releases before the move wrote it: the clean bucket."""
    data = c.store.get_bytes(c.settings.artifacts_bucket, rec.artifact_key)
    c.store.put_bytes(c.settings.clean_bucket, rec.artifact_key, data, "application/json")
    c.store.delete(c.settings.artifacts_bucket, rec.artifact_key)
    assert artifact_in(c, rec) == {"clean_bucket"}


def test_extract_writes_the_artifact_to_its_own_bucket_only(c):
    rec = extracted(c)
    assert rec.status == FileStatus.EXTRACTED
    assert artifact_in(c, rec) == {"artifacts_bucket"}


def test_the_extract_stage_never_writes_or_deletes_in_the_clean_bucket(c):
    # from step 3 its storage key may only read there (seaweedfs/s3.json): a write would be refused, retried and
    # dead-lettered. Its own cleanup of a version that died meanwhile included
    clean, touched = c.settings.clean_bucket, []
    for name in ("put_bytes", "delete", "copy"):
        real = getattr(c.store, name)

        def record(*args, _real=real, _name=name):
            touched.append((_name, args[2] if _name == "copy" else args[0]))
            return _real(*args)
        setattr(c.extract_stage.store, name, record)
    c.identity.resolve(ALICE)
    rec = c.repo.get(upload(c, ALICE, "plan.txt", TEXT)["file_id"])
    c.scan_stage.handle({"file_id": rec.file_id, "version": rec.version})
    touched.clear()
    transition = c.repo.transition

    def dies_meanwhile(file_id, *args, **kw):   # deleted while it was being extracted: the stage cleans up
        c.uploads.delete(ALICE, file_id)
        return transition(file_id, *args, **kw)
    c.extract_stage.repo.transition = dies_meanwhile
    c.extract_stage.handle({"file_id": rec.file_id, "version": rec.version})
    assert touched and all(bucket != clean for _, bucket in touched)
    assert artifact_in(c, rec) == set()


def test_an_artifact_the_previous_release_wrote_is_still_indexed(c):
    rec = extracted(c)
    written_by_an_earlier_release(c, rec)
    drain(c)
    assert c.repo.get(rec.file_id).current_version == rec.version
    assert c.search.search(ALICE, "kraken")["results"]


def test_a_reindex_reads_an_artifact_the_previous_release_wrote(c):
    from giodat.adapters.memory import MemorySearchIndex
    from giodat.reindex import Reindexer
    rec = extracted(c)
    drain(c)
    written_by_an_earlier_release(c, rec)
    result = Reindexer(c.settings, c.repo, c.store, c.embedder, MemorySearchIndex()).run()
    assert result.files == 1 and not result.missing_artifacts


@pytest.mark.parametrize("where", ["artifacts_bucket", "clean_bucket"])
def test_a_restore_copies_the_artifact_from_wherever_the_source_has_it_to_its_own_bucket(c, where):
    rec = extracted(c)
    drain(c)
    if where == "clean_bucket":
        written_by_an_earlier_release(c, rec)
    resp = c.uploads.new_version(ALICE, rec.file_id, init_body("plan.txt", TEXT + b" v2"), None, None)
    c.store.upload_post(resp["upload"], TEXT + b" v2")
    c.uploads.complete(ALICE, rec.file_id)
    c.finalizer.finalize(rec.file_id, resp["version"])
    drain(c)
    restored = c.uploads.restore(ALICE, rec.file_id, rec.version)
    drain(c)
    copy = c.repo.get(rec.file_id, restored["version"])
    assert copy.status == FileStatus.INDEXED and c.repo.get(rec.file_id).current_version == copy.version
    assert artifact_in(c, copy) == {"artifacts_bucket"}


@pytest.mark.parametrize("where", ["artifacts_bucket", "clean_bucket"])
def test_deleting_a_file_removes_its_artifact_from_both_buckets(c, where):
    rec = extracted(c)
    drain(c)
    if where == "clean_bucket":
        written_by_an_earlier_release(c, rec)
    c.uploads.delete(ALICE, rec.file_id)
    drain(c)
    assert artifact_in(c, rec) == set()


# ------------------------------------------------------------------ moving the old ones (admin move-artifacts)
def test_moving_puts_every_old_artifact_in_its_own_bucket_and_takes_it_out_of_the_clean_one(c):
    old, both = extracted(c), None
    drain(c)
    written_by_an_earlier_release(c, old)
    c.identity.resolve(ALICE)
    both = c.repo.get(upload(c, ALICE, "other.txt", TEXT + b" other")["file_id"])
    drain(c)
    data = c.store.get_bytes(c.settings.artifacts_bucket, both.artifact_key)
    c.store.put_bytes(c.settings.clean_bucket, both.artifact_key, data, "application/json")   # step 1 wrote both
    files_before = {k for b, k in c.store.objects if b == c.settings.clean_bucket and not k.startswith("artifacts/")}
    assert files_before

    counts = {"moved": 1, "copies_removed": 1, "gone": 0}
    assert artifacts.move_old(c.store, c.settings, apply=False) == {**counts, "apply": False}
    assert artifact_in(c, old) == {"clean_bucket"}                      # a dry run changes nothing
    assert artifacts.move_old(c.store, c.settings, apply=True) == {**counts, "apply": True}
    assert artifact_in(c, old) == artifact_in(c, both) == {"artifacts_bucket"}
    assert {k for b, k in c.store.objects if b == c.settings.clean_bucket} == files_before   # the files stay
    assert artifacts.move_old(c.store, c.settings, apply=True) == {"moved": 0, "copies_removed": 0, "gone": 0,
                                                                    "apply": True}
    assert c.search.search(ALICE, "kraken")["results"]


def test_an_artifact_deleted_while_the_move_runs_is_skipped_and_the_move_goes_on(c):
    first = extracted(c)
    drain(c)
    written_by_an_earlier_release(c, first)
    c.identity.resolve(ALICE)
    second = c.repo.get(upload(c, ALICE, "other.txt", TEXT + b" other")["file_id"])
    drain(c)
    written_by_an_earlier_release(c, second)
    copy, raced = c.store.copy, []

    def deleted_first(src_bucket, key, *rest):   # an ending removed it between the listing and the copy
        if not raced:
            raced.append(key)
            c.store.delete(src_bucket, key)
        return copy(src_bucket, key, *rest)
    c.store.copy = deleted_first
    assert artifacts.move_old(c.store, c.settings, apply=True) == {"moved": 1, "copies_removed": 0, "gone": 1,
                                                                    "apply": True}
    gone, moved = (first, second) if raced[0] == first.artifact_key else (second, first)
    assert artifact_in(c, gone) == set() and artifact_in(c, moved) == {"artifacts_bucket"}
