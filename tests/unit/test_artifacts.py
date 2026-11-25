"""A version's artifact (its extracted text, `artifacts/<key>/chunks.json`) lives in its own bucket (ADR 70), so the
extract worker, which opens hostile files, never needs to write the bucket users download from. Since the move's
last step (ADR 71's step 3) the clean bucket plays no part: artifacts are written, read, copied and deleted in the
artifacts bucket only."""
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


def left_in_the_clean_bucket(c, rec):
    """Its artifact where releases before the move wrote it (the move took every one of these out; a stray one
    must not be read)."""
    data = c.store.get_bytes(c.settings.artifacts_bucket, rec.artifact_key)
    c.store.put_bytes(c.settings.clean_bucket, rec.artifact_key, data, "application/json")
    c.store.delete(c.settings.artifacts_bucket, rec.artifact_key)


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


def test_an_artifact_only_in_the_clean_bucket_is_never_read(c):
    # the fallback is gone (step 3): the clean bucket holds the files users download, never extracted text
    from giodat.adapters.memory import MemorySearchIndex
    from giodat.reindex import Reindexer
    rec = extracted(c)
    drain(c)
    left_in_the_clean_bucket(c, rec)
    result = Reindexer(c.settings, c.repo, c.store, c.embedder, MemorySearchIndex()).run()
    assert result.missing_artifacts == [rec.file_id]


def test_a_restore_copies_the_artifact_within_its_own_bucket(c):
    rec = extracted(c)
    drain(c)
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


def test_deleting_a_file_removes_its_artifact(c):
    rec = extracted(c)
    drain(c)
    c.uploads.delete(ALICE, rec.file_id)
    drain(c)
    assert artifact_in(c, rec) == set()
