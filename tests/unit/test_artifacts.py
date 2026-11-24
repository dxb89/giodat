"""A version's artifact (its extracted text, `artifacts/<key>/chunks.json`) in its own bucket (ADR 70), so the extract
worker, which opens hostile files, no longer needs to write the bucket users download from.

This release is the move's first step (expand): an artifact is written to the artifacts bucket and, for the previous
release still reading it there during a rollout, to the clean bucket; it's read from the artifacts bucket first and
from the clean bucket after (one the previous release wrote); every ending deletes both."""
import pytest
from helpers import drain, init_body, upload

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


def written_by_the_previous_release(c, rec):
    """Its artifact only where the previous release writes it: the clean bucket."""
    c.store.delete(c.settings.artifacts_bucket, rec.artifact_key)
    assert artifact_in(c, rec) == {"clean_bucket"}


def test_extract_writes_the_artifact_to_its_own_bucket_and_for_the_previous_release_the_clean_one(c):
    rec = extracted(c)
    assert rec.status == FileStatus.EXTRACTED
    assert artifact_in(c, rec) == {"artifacts_bucket", "clean_bucket"}
    assert c.store.get_bytes(c.settings.artifacts_bucket, rec.artifact_key) == \
        c.store.get_bytes(c.settings.clean_bucket, rec.artifact_key)


def test_an_artifact_the_previous_release_wrote_is_still_indexed(c):
    rec = extracted(c)
    written_by_the_previous_release(c, rec)
    drain(c)
    assert c.repo.get(rec.file_id).current_version == rec.version
    assert c.search.search(ALICE, "kraken")["results"]


def test_a_reindex_reads_an_artifact_the_previous_release_wrote(c):
    from giodat.adapters.memory import MemorySearchIndex
    from giodat.reindex import Reindexer
    rec = extracted(c)
    drain(c)
    written_by_the_previous_release(c, rec)
    result = Reindexer(c.settings, c.repo, c.store, c.embedder, MemorySearchIndex()).run()
    assert result.files == 1 and not result.missing_artifacts


@pytest.mark.parametrize("where", ["both", "clean_bucket"])
def test_a_restore_copies_the_artifact_wherever_the_source_has_it_to_both_buckets(c, where):
    rec = extracted(c)
    drain(c)
    if where == "clean_bucket":
        written_by_the_previous_release(c, rec)
    resp = c.uploads.new_version(ALICE, rec.file_id, init_body("plan.txt", TEXT + b" v2"), None, None)
    c.store.upload_post(resp["upload"], TEXT + b" v2")
    c.uploads.complete(ALICE, rec.file_id)
    c.finalizer.finalize(rec.file_id, resp["version"])
    drain(c)
    restored = c.uploads.restore(ALICE, rec.file_id, rec.version)
    drain(c)
    copy = c.repo.get(rec.file_id, restored["version"])
    assert copy.status == FileStatus.INDEXED and c.repo.get(rec.file_id).current_version == copy.version
    assert artifact_in(c, copy) == {"artifacts_bucket", "clean_bucket"}


@pytest.mark.parametrize("where", ["both", "clean_bucket"])
def test_deleting_a_file_removes_its_artifact_from_both_buckets(c, where):
    rec = extracted(c)
    drain(c)
    if where == "clean_bucket":
        written_by_the_previous_release(c, rec)
    c.uploads.delete(ALICE, rec.file_id)
    drain(c)
    assert artifact_in(c, rec) == set()
