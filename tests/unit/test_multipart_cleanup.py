"""Multipart uploads that nothing will complete are aborted: on the spot when
setting up an upload fails, and by the housekeeping sweep (plus the bucket's
lifecycle rule) for anything that slips through."""
import datetime as dt
import json
from pathlib import Path

import pytest

from helpers import init_body
from searchsvc.config import Settings
from searchsvc.domain import User

ALICE = User("alice", "acme")
BIG = b"m" * 1500  # over the test multipart threshold


def live_uploads(c):
    return list(c.store.list_multipart_uploads(c.settings.untrusted_bucket))


def test_db_failure_while_starting_an_upload_aborts_the_multipart(c, monkeypatch):
    def db_down(rec):
        raise ConnectionError("database unavailable")
    monkeypatch.setattr(c.repo, "create", db_down)
    with pytest.raises(ConnectionError):
        c.uploads.init_upload(ALICE, init_body("big.txt", BIG), None)
    assert live_uploads(c) == []


def test_abort_failing_too_still_raises_the_original_error(c, monkeypatch):
    monkeypatch.setattr(c.repo, "create", lambda rec: (_ for _ in ()).throw(ConnectionError("db down")))
    monkeypatch.setattr(c.store, "abort_multipart", lambda *a: (_ for _ in ()).throw(TimeoutError("s3 slow")))
    with pytest.raises(ConnectionError, match="db down"):  # not masked by the abort failure
        c.uploads.init_upload(ALICE, init_body("big.txt", BIG), None)


def test_db_failure_while_starting_a_new_version_aborts_the_multipart(c, monkeypatch):
    from helpers import drain, upload
    fid = upload(c, ALICE, "doc.txt", b"version one")["file_id"]
    drain(c)
    real = c.repo.transition

    def fail_upload_id(file_id, from_statuses, to, **kw):
        if "upload_id" in kw:
            raise TimeoutError("statement timeout")
        return real(file_id, from_statuses, to, **kw)
    monkeypatch.setattr(c.repo, "transition", fail_upload_id)
    with pytest.raises(TimeoutError):
        c.uploads.new_version(ALICE, fid, init_body("doc.txt", BIG), None, None)
    assert live_uploads(c) == []


def test_housekeeping_aborts_only_stale_multipart_uploads(c):
    now = 1_900_000_000.0
    bucket = c.settings.untrusted_bucket
    c.store.clock = lambda: now - c.settings.multipart_max_age_s - 60  # an orphan from 26 h ago
    orphan = c.store.create_multipart(bucket, "uploads/orphan", "text/plain")
    c.store.clock = lambda: now - 3600  # an hour-old upload someone may still resume
    recent = c.store.create_multipart(bucket, "uploads/recent", "text/plain")
    c.store.create_multipart("some-other-bucket", "x", "text/plain")  # not ours to touch

    from searchsvc.finalizer import Housekeeper
    hk = Housekeeper(c.settings, c.repo, clock=lambda: now, store=c.store)
    assert hk.abort_stale_multipart(now) == 1
    assert [u["upload_id"] for u in live_uploads(c)] == [recent]
    assert orphan not in c.store.uploads
    assert hk.run_once()["multipart_aborted"] == 0  # part of the regular run; nothing left to do


def test_sweep_never_cuts_off_a_resumable_upload():
    with pytest.raises(ValueError, match="MULTIPART_MAX_AGE_S"):
        Settings(pending_ttl_s=24 * 3600, multipart_max_age_s=12 * 3600)


def test_s3_listing_follows_pagination():
    from searchsvc.adapters.s3 import S3ObjectStore

    t = dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc)
    pages = [
        {"Uploads": [{"Key": "a", "UploadId": "1", "Initiated": t}], "IsTruncated": True,
         "NextKeyMarker": "a", "NextUploadIdMarker": "1"},
        {"Uploads": [{"Key": "b", "UploadId": "2", "Initiated": t}], "IsTruncated": False},
    ]
    calls = []

    class Client:
        def list_multipart_uploads(self, **kw):
            calls.append(kw)
            return pages[len(calls) - 1]
    store = object.__new__(S3ObjectStore)
    store.client = Client()
    assert [u["key"] for u in store.list_multipart_uploads("bkt")] == ["a", "b"]
    assert calls[1] == {"Bucket": "bkt", "KeyMarker": "a", "UploadIdMarker": "1"}
    calls.clear()
    assert next(iter(store.list_multipart_uploads("bkt")))["initiated"] == t.timestamp()


def test_bucket_lifecycle_rule_aborts_incomplete_uploads_after_a_day():
    rule = json.loads((Path(__file__).parents[2] / "seaweedfs" / "lifecycle.json").read_text())["Rules"][0]
    assert rule["Status"] == "Enabled" and rule["Filter"] == {"Prefix": ""}
    assert rule["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}
