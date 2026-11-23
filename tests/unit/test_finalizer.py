import time
from urllib.parse import quote

import pytest
from helpers import init_body, upload

from giodat.domain import FileStatus

DATA = b"some text content " * 5


@pytest.fixture
def c(settings):
    """PUT mode: the store doesn't pin size/type, so the finalizer's own
    verification is what stands between bad bytes and the pipeline."""
    from dataclasses import replace

    from giodat.bootstrap import Container
    return Container(replace(settings, upload_method="put"), memory=True)


def s3_event(c, key, name="ObjectCreated:Put", bucket=None):
    return {"Records": [{"eventName": name, "s3": {
        "bucket": {"name": bucket or c.settings.untrusted_bucket},
        "object": {"key": quote(key), "size": 1}}}]}


def pending(c, user, data=DATA, filename="a.txt"):
    resp = c.uploads.init_upload(user, init_body(filename, data), None)
    c.store.upload_url(resp["upload"]["url"], data)
    return c.repo.get(resp["file_id"])


def test_event_finalizes_upload(c, alice):
    rec = pending(c, alice)
    assert c.finalizer.handle_s3_event(s3_event(c, rec.object_key)) == [rec.file_id]
    assert c.repo.get(rec.file_id).status == FileStatus.UPLOADED


def test_handle_message_routes_finalize_requests(c, alice):
    rec = pending(c, alice)
    assert c.finalizer.handle_message({"finalize": rec.file_id}) == [rec.file_id]
    assert c.repo.get(rec.file_id).status == FileStatus.UPLOADED


def test_store_checksum_skips_streaming(c, alice):
    rec = pending(c, alice)
    c.store.checksums[(c.settings.untrusted_bucket, rec.object_key)] = rec.sha256
    assert c.finalizer.finalize(rec.file_id).status == FileStatus.UPLOADED
    assert c.store.stream_reads == 0


def test_store_checksum_mismatch_rejects(c, alice):
    rec = pending(c, alice)
    c.store.checksums[(c.settings.untrusted_bucket, rec.object_key)] = "0" * 64
    assert c.finalizer.finalize(rec.file_id).status == FileStatus.REJECTED


def test_duplicate_events_publish_once(c, alice):
    rec = pending(c, alice)
    for _ in range(3):
        c.finalizer.handle_s3_event(s3_event(c, rec.object_key))
    c.uploads.complete(alice, rec.file_id)  # client call after the event: no-op
    assert [m.topic for m in c.repo.fetch_outbox()] == [c.settings.topics.uploaded]


def test_url_encoded_keys_are_decoded(c):
    # parse_object_key would reject the still-encoded form; decoding must happen first
    rec_key = "acme/" + "a" * 32 + "/v1"
    event = {"Records": [{"eventName": "ObjectCreated:Put", "s3": {
        "bucket": {"name": c.settings.untrusted_bucket}, "object": {"key": rec_key.replace("/", "%2F")}}}]}
    assert c.finalizer.handle_s3_event(event) == ["a" * 32]  # unknown file: handled as orphan


def test_ignores_other_buckets_events_and_foreign_keys(c, alice):
    rec = pending(c, alice)
    assert c.finalizer.handle_s3_event(s3_event(c, rec.object_key, bucket="other")) == []
    assert c.finalizer.handle_s3_event(s3_event(c, rec.object_key, name="ObjectRemoved:Delete")) == []
    assert c.finalizer.handle_s3_event(s3_event(c, "random/thing.txt")) == []
    assert c.repo.get(rec.file_id).status == FileStatus.PENDING


def test_event_before_object_exists_is_noop(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    rec = c.repo.get(resp["file_id"])
    c.finalizer.handle_s3_event(s3_event(c, rec.object_key))
    assert c.repo.get(rec.file_id).status == FileStatus.PENDING


def test_checksum_mismatch_rejects_and_deletes(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    tampered = DATA[:-1] + b"X"  # same size, different bytes
    c.store.upload_url(resp["upload"]["url"], tampered)
    rec = c.finalizer.finalize(resp["file_id"])
    assert rec.status == FileStatus.REJECTED and rec.reason == "checksum mismatch"
    # nothing reaches the pipeline; the only message is the deletion of the rejected bytes
    assert [(m.topic, m.payload["scope"]) for m in c.repo.fetch_outbox()] == [(c.settings.topics.deleted, "version")]
    from helpers import drain
    drain(c)
    assert c.store.head(c.settings.untrusted_bucket, rec.object_key) is None


def test_a_rejected_upload_leaves_no_bytes_even_if_storage_fails_right_after(c, alice):
    # the rejection is committed; if the process dies (or storage fails) before the bytes are
    # deleted, nothing retries a version that's already rejected: its bytes would stay forever,
    # outside the quota. The cleanup must ride the same transaction (the outbox).
    from helpers import drain

    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    c.store.upload_url(resp["upload"]["url"], DATA[:-1] + b"X")
    real_delete = c.store.delete

    def crash_on_untrusted(bucket, key):
        if bucket == c.settings.untrusted_bucket:
            raise ConnectionError("storage went away")
        real_delete(bucket, key)

    c.store.delete = crash_on_untrusted
    try:
        c.finalizer.finalize(resp["file_id"])
    except ConnectionError:
        pass  # a direct delete after the transition: the handler dies there, the version stays rejected
    c.store.delete = real_delete
    rec = c.repo.get(resp["file_id"])
    assert rec.status == FileStatus.REJECTED
    drain(c)
    assert c.store.head(c.settings.untrusted_bucket, rec.object_key) is None


def test_size_mismatch_rejects(c, alice):
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    c.store.upload_url(resp["upload"]["url"], DATA + b"extra")
    rec = c.finalizer.finalize(resp["file_id"])
    assert rec.status == FileStatus.REJECTED and "size mismatch" in rec.reason


def test_an_upload_whose_bytes_arrived_is_verified_even_after_its_deadline(c, alice):
    # its storage event was lost (a Kafka outage) and the reconciler gets to it after the deadline:
    # the bytes are there and match, so it's an upload, not an expired one
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    c.store.upload_url(resp["upload"]["url"], DATA)
    rec = c.repo.get(resp["file_id"])
    c.finalizer.clock = lambda: rec.expires_at + 3600
    assert c.finalizer.finalize(rec.file_id).status == FileStatus.UPLOADED


def test_wrong_bytes_that_arrived_after_the_deadline_are_rejected_not_expired(c, alice):
    # verified like any upload: what arrived isn't the file declared (and its bytes go, quota released)
    resp = c.uploads.init_upload(alice, init_body("a.txt", DATA), None)
    c.store.upload_url(resp["upload"]["url"], DATA[:-1] + b"X")
    rec = c.repo.get(resp["file_id"])
    c.finalizer.clock = lambda: rec.expires_at + 3600
    out = c.finalizer.finalize(rec.file_id)
    assert (out.status, out.reason_code) == (FileStatus.REJECTED, "checksum_mismatch")


def test_expired_upload_is_expired_and_cleaned(c, alice):
    data = b"z" * 1500
    resp = c.uploads.init_upload(alice, init_body("big.txt", data), None)
    rec = c.repo.get(resp["file_id"])
    c.finalizer.clock = lambda: rec.expires_at + 1
    out = c.finalizer.finalize(rec.file_id)
    assert out.status == FileStatus.EXPIRED
    from helpers import drain
    drain(c)  # the deleter aborts it: the deletion message carries the upload id
    assert rec.upload_id not in c.store.uploads  # multipart aborted


def test_reconciler_finalizes_lost_events_and_expires(c, alice, bob):
    lost = pending(c, alice)
    abandoned = c.repo.get(c.uploads.init_upload(bob, init_body("b.txt", b"bbbb"), None)["file_id"])
    later = abandoned.expires_at + 10
    c.reconciler.clock = lambda: later
    c.finalizer.clock = lambda: lost.created_at + 120  # lost one is still within its TTL
    counts = c.reconciler.run_once()
    assert counts["checked"] == 2 and counts["finalized"] == 1
    assert c.repo.get(lost.file_id).status == FileStatus.UPLOADED

    c.finalizer.clock = lambda: later
    counts = c.reconciler.run_once()
    assert counts == {"checked": 1, "finalized": 0, "expired": 1, "rejected": 0, "stuck": 0, "backlog": 0, "outage": 0,
                      "requeued": 0, "failed": 0, "finalize_error": 0}


def test_reconciler_skips_recent(c, alice):
    pending(c, alice)
    assert c.reconciler.run_once()["checked"] == 0  # younger than reconcile_after_s


def test_relay_publishes_then_marks_sent(c, alice):
    upload(c, alice, "a.txt", DATA)
    assert c.relay.run_once() == 2  # finalize request + uploaded event
    assert c.bus.messages(c.settings.topics.uploaded)[0]["mime"] == "text/plain"
    assert c.bus.messages(c.settings.topics.s3_events)[0]["finalize"]
    assert c.relay.run_once() == 0


def test_relay_does_not_mark_sent_if_flush_fails(c, alice):
    upload(c, alice, "a.txt", DATA)

    def boom():
        raise RuntimeError("broker down")
    c.bus.flush = boom
    try:
        c.relay.run_once()
    except RuntimeError:
        pass
    assert len(c.repo.fetch_outbox()) == 2  # nothing marked sent: retried (at-least-once)


# ------------------------------------------------------------------ stuck stages
def stuck_file(c, user):
    rec = upload(c, user, "a.txt", DATA)  # status uploaded, uploaded-message in outbox
    c.relay.run_once()  # "published"... but no scan worker ever processes it (lost / DLQ'd)
    return c.repo.get(rec["file_id"])


def test_reconciler_requeues_stuck_stage_then_fails(c, alice):
    rec = stuck_file(c, alice)
    t = rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.clock = lambda: t

    counts = c.reconciler.run_once()
    assert counts["stuck"] == 1 and counts["requeued"] == 1
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.UPLOADED and after.attempts == 1
    requeued = [m for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.uploaded]
    assert requeued and requeued[-1].payload["file_id"] == rec.file_id

    assert c.reconciler.run_once()["stuck"] == 0  # updated_at bumped: not stuck yet

    for _ in range(2, 4):
        t += c.settings.stuck_after_s + 1
        c.reconciler.run_once()
    final = c.repo.get(rec.file_id)
    assert final.status == FileStatus.FAILED and "stuck in uploaded" in final.reason


def test_attempts_reset_when_status_advances(c, alice):
    rec = stuck_file(c, alice)
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.run_once()
    assert c.repo.get(rec.file_id).attempts == 1
    c.scan_stage.handle({"file_id": rec.file_id})
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.SCANNED and after.attempts == 0


def test_requeued_stage_message_is_processed(c, alice):
    from helpers import drain
    rec = stuck_file(c, alice)
    c.bus.log.clear()  # simulate the original message being lost
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.run_once()
    drain(c)
    assert c.repo.get(rec.file_id).status == FileStatus.INDEXED


# ------------------------------------------------------------------ relay + housekeeping
def test_relay_only_marks_sent_after_successful_send(c, alice):
    upload(c, alice, "a.txt", DATA)
    sent = []
    assert c.repo.relay_outbox(10, sent.extend) == 2
    assert c.repo.relay_outbox(10, sent.extend) == 0
    assert len(sent) == 2


def test_housekeeping_purges_old_outbox_and_idempotency_keys(c, alice):
    upload(c, alice, "a.txt", DATA, idem="k1")
    c.relay.run_once()
    far_future = time.time() + 30 * 24 * 3600
    c.housekeeper.clock = lambda: far_future
    result = c.housekeeper.run_once()
    assert {k: result[k] for k in ("outbox_purged", "idempotency_expired", "versions_pruned", "audit_purged")} == \
        {"outbox_purged": 2, "idempotency_expired": 1, "versions_pruned": 0, "audit_purged": 0}
    assert c.repo.find_by_idempotency("alice", "k1") is None


def test_one_failing_housekeeping_job_does_not_skip_the_others(c):
    def stuck():
        raise TimeoutError("canceling statement due to statement timeout")
    c.repo.purge_audit = lambda before: stuck()
    out = c.housekeeper.run_once()
    assert "audit_purged" not in out  # failed (logged), and the jobs after it still ran:
    assert {"usage_rows", "multipart_aborted"} <= set(out)


def test_housekeeping_counts_a_failing_job_and_marks_only_a_complete_run(c):
    # what HousekeepingJobFailing and HousekeepingNotCompleting watch (observability/alerts.yml)
    from giodat import metrics
    now = [1_800_000_000.0]
    c.housekeeper.clock = lambda: now[0]
    c.housekeeper.run_once()
    assert metrics.HOUSEKEEPING_COMPLETED.value() == now[0]
    failed = metrics.HOUSEKEEPING_JOB_FAILED.value(task="audit_purged")
    purge = c.repo.purge_audit

    def stuck(before):
        raise TimeoutError("canceling statement due to statement timeout")
    c.repo.purge_audit = stuck
    now[0] += 3600
    c.housekeeper.run_once()
    assert metrics.HOUSEKEEPING_JOB_FAILED.value(task="audit_purged") == failed + 1
    assert metrics.HOUSEKEEPING_COMPLETED.value() == now[0] - 3600   # not complete: the mark stays
    c.repo.purge_audit = purge


def test_a_restarted_housekeeping_exports_its_start_and_every_jobs_counter_at_its_first_run(c):
    # a series exists only once it has a value: a restart followed by runs that never complete (here a job failing from
    # the first) must still leave the alerts something to fire on (observability/alerts.yml)
    from giodat import metrics
    from giodat.finalizer import Housekeeper
    start = 1_900_000_000.0
    hk = Housekeeper(c.settings, c.repo, clock=lambda: start, usage=c.usage, store=c.store, billing=c.billing)

    def stuck(before):
        raise TimeoutError("canceling statement due to statement timeout")
    purge, c.repo.purge_audit = c.repo.purge_audit, stuck
    out = hk.run_once()
    c.repo.purge_audit = purge
    assert "audit_purged" not in out
    assert metrics.HOUSEKEEPING_COMPLETED.value() == start            # the clock runs from the start
    lines = "\n".join(metrics.HOUSEKEEPING_JOB_FAILED.render())
    assert all(f'task="{job}"' in lines for job in ("usage_rows", "billing_closed", "multipart_aborted"))
