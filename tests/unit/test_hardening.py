"""Tests for: search access check, quota counter, metrics, tracing, logging."""
import io
import json
import logging
import threading
import urllib.request

import pytest
from helpers import drain, init_body, upload

from searchsvc import metrics
from searchsvc.domain import FileStatus, QuotaExceeded, User
from searchsvc.obs import JsonFormatter, clean_trace_id, current_trace_id, stamp, trace

ALICE = User("alice", "acme", email="alice@acme.com")
BOB = User("bob", "acme", email="bob@acme.com")
TEXT = b"zebra migration plan for the elasticsearch cluster"


# ------------------------------------------------------------------ 1. search access check
def indexed(c, user=ALICE, name="plan.txt", data=TEXT):
    c.identity.resolve(user)
    rec = upload(c, user, name, data)
    drain(c)
    return rec["file_id"]


def test_deleted_file_hidden_before_index_catches_up(c):
    fid = indexed(c)
    c.uploads.delete(ALICE, fid)  # deleter worker has NOT run yet
    assert any(d["file_id"] == fid for d in c.index.docs.values())  # still in the index
    before = metrics.SEARCH_FILTERED.value()
    assert c.search.search(ALICE, "zebra migration")["results"] == []
    assert metrics.SEARCH_FILTERED.value() == before + 1


def test_revoked_share_hidden_before_acl_worker_runs(c):
    c.identity.resolve(BOB)
    fid = indexed(c)
    c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})
    drain(c)
    assert c.search.search(BOB, "zebra")["results"]
    c.sharing.unshare(ALICE, fid, "bob")  # acl worker hasn't run: index still says bob may see it
    assert any("bob" in d["acl"] for d in c.index.docs.values())
    assert c.search.search(BOB, "zebra")["results"] == []


def test_filtering_keeps_k_results_when_some_are_dropped(c):
    ids = [indexed(c, name=f"f{i}.txt", data=TEXT + f" copy{i}".encode()) for i in range(4)]
    c.uploads.delete(ALICE, ids[0])
    c.uploads.delete(ALICE, ids[1])
    results = c.search.search(ALICE, "zebra", k=2)["results"]
    assert len(results) == 2 and {r["file_id"] for r in results} <= set(ids[2:])


def test_current_version_stays_searchable_while_new_version_processes(c):
    fid = indexed(c)
    upload(c, ALICE, "plan.txt", TEXT + b" v2 draft", verify=False) if False else None
    c.uploads.new_version(ALICE, fid, init_body("plan.txt", b"brand new zebra text v2"), None, None)
    assert c.repo.get(fid).status == FileStatus.PENDING  # v2 pending
    hits = c.search.search(ALICE, "zebra migration")["results"]
    assert hits and hits[0]["file_id"] == fid and hits[0]["version"] == 1


# ------------------------------------------------------------------ 5. quota counter
def test_counter_reserves_and_releases(c):
    c.identity.resolve(ALICE)
    assert c.repo.reserved_bytes("acme") == 0
    r1 = c.uploads.init_upload(ALICE, init_body("a.txt", b"x" * 100), None)
    assert c.repo.reserved_bytes("acme") == 100  # pending uploads reserve
    rec = upload(c, ALICE, "b.txt", b"y" * 50)
    assert c.repo.reserved_bytes("acme") == 150
    c.uploads.delete(ALICE, rec["file_id"])
    assert c.repo.reserved_bytes("acme") == 100  # released on delete
    c.uploads.delete(ALICE, rec["file_id"])
    assert c.repo.reserved_bytes("acme") == 100  # no double release
    c.finalizer.clock = lambda: c.repo.get(r1["file_id"]).expires_at + 1
    c.finalizer.finalize(r1["file_id"])  # expires
    assert c.repo.reserved_bytes("acme") == 0


def test_counter_released_on_rejection(c):
    from searchsvc.adapters.memory import EICAR
    c.identity.resolve(ALICE)
    rec = upload(c, ALICE, "v.txt", b"x " + EICAR)
    assert c.repo.reserved_bytes("acme") > 0
    drain(c)
    assert c.repo.get(rec["file_id"]).status == FileStatus.REJECTED
    assert c.repo.reserved_bytes("acme") == 0


def test_counter_is_race_free_under_concurrency(c):
    c.identity.resolve(ALICE)
    c.admin.update_tenant("acme", quota_bytes=1000)
    ok, refused = [], []

    def worker(i):
        try:
            c.uploads.init_upload(ALICE, init_body(f"f{i}.txt", f"{i:03d}".encode() * 33 + b"x"), None)
            ok.append(i)
        except QuotaExceeded:
            refused.append(i)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(25)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 10 and len(refused) == 15  # 100 bytes each, quota 1000: never overshoots
    assert c.repo.reserved_bytes("acme") == 1000


def test_create_requires_tenant_row(c):
    from searchsvc.domain import FileRecord
    with pytest.raises(ValueError, match="tenant"):
        c.repo.create(FileRecord("a" * 32, "u", "ghost", "a.txt", "text/plain", 1, "a" * 64))


# ------------------------------------------------------------------ 9. metrics
def test_metrics_exposition_format():
    reg_before = metrics.REGISTRY.render()
    metrics.STAGE_MESSAGES.inc(stage="unit", outcome="ok")
    metrics.STAGE_LATENCY.observe(0.03, stage="unit")
    text = metrics.REGISTRY.render()
    assert 'searchsvc_stage_messages_total{stage="unit",outcome="ok"}' in text
    assert '# TYPE searchsvc_stage_duration_seconds histogram' in text
    assert 'searchsvc_stage_duration_seconds_bucket{stage="unit",le="0.025"} 0' in text
    assert 'searchsvc_stage_duration_seconds_bucket{stage="unit",le="0.05"} 1' in text
    assert 'searchsvc_stage_duration_seconds_bucket{stage="unit",le="+Inf"} 1' in text
    assert 'searchsvc_stage_duration_seconds_count{stage="unit"} 1' in text
    assert reg_before != text


def test_metric_label_validation_and_escaping():
    with pytest.raises(ValueError):
        metrics.STAGE_MESSAGES.inc(stage="x")  # missing label
    with pytest.raises(ValueError):
        metrics.OUTBOX_PUBLISHED.inc(-1)
    metrics.UPLOAD_REJECTED.inc(reason='quo"te\nnl')
    assert r'reason="quo\"te\nnl"' in metrics.REGISTRY.render()


def test_pipeline_emits_stage_and_relay_metrics(c):
    before_ok = metrics.STAGE_MESSAGES.value(stage="scan", outcome="ok")
    before_pub = metrics.OUTBOX_PUBLISHED.value()
    indexed(c)
    assert metrics.STAGE_MESSAGES.value(stage="scan", outcome="ok") == before_ok + 1
    assert metrics.STAGE_LATENCY.count(stage="index") >= 1
    assert metrics.OUTBOX_PUBLISHED.value() > before_pub
    assert metrics.FILE_TRANSITIONS.value(to="indexed") >= 1
    assert metrics.OUTBOX_OLDEST_AGE.value() == 0.0  # drained


def test_worker_metrics_http_endpoint():
    server = metrics.serve(0) or None
    assert server is None  # port 0 disables
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = metrics.serve(port, host="127.0.0.1")
    assert server is not None
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        assert "# TYPE searchsvc_http_requests_total counter" in body or "searchsvc_" in body
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5).read() == b"ok\n"
    finally:
        server.shutdown()


# ------------------------------------------------------------------ 9. tracing + logs
def test_trace_id_validation():
    assert clean_trace_id("abc-123_XYZ-0000") == "abc-123_XYZ-0000"
    for bad in (None, "", "short", "has spaces in it", "x" * 65, "inject\nnewline-1234"):
        assert len(clean_trace_id(bad)) == 32


def test_stamp_adds_trace_without_overwriting():
    assert stamp({"a": 1}) == {"a": 1}  # no active trace
    with trace("request-12345678") as tid:
        assert current_trace_id() == tid
        assert stamp({"a": 1}) == {"a": 1, "trace_id": "request-12345678"}
        assert stamp({"trace_id": "upstream-1234"})["trace_id"] == "upstream-1234"
    assert current_trace_id() is None


def test_trace_id_follows_file_through_whole_pipeline(c):
    c.identity.resolve(ALICE)
    with trace("upload-req-0001"):
        rec = upload(c, ALICE, "a.txt", TEXT)
    drain(c)
    assert c.repo.get(rec["file_id"]).status == FileStatus.INDEXED
    traced = [(topic, v.get("trace_id")) for topic, msgs in c.bus.log.items() for _, v in msgs]
    topics = {t for t, _ in traced}
    assert {"files.uploaded", "files.scanned", "files.extracted"} <= topics
    assert {tid for _, tid in traced} == {"upload-req-0001"}  # one id across every hop


def test_json_log_lines_carry_trace_and_fields():
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    log = logging.getLogger("test.json")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with trace("trace-abcdef12"):
            log.info("scan %s", "ok", extra={"fields": {"file_id": "f1", "ms": 3.2}})
    finally:
        log.removeHandler(handler)
    line = json.loads(buf.getvalue())
    assert line["msg"] == "scan ok" and line["trace_id"] == "trace-abcdef12"
    assert line["file_id"] == "f1" and line["level"] == "info" and line["ts"].endswith("Z")


def test_ratelimit_rejections_are_counted():
    from searchsvc.adapters.memory import MemoryRateLimiter
    from searchsvc.config import RateLimit
    from searchsvc.ratelimit import RateLimited, enforce
    rl = MemoryRateLimiter()
    before = metrics.RATELIMIT_REJECTED.value(route="search", scope="user")
    lim = RateLimit(60, 1)
    enforce(rl, "search", "u1", "t1", lim, RateLimit(600, 100))
    with pytest.raises(RateLimited):
        enforce(rl, "search", "u1", "t1", lim, RateLimit(600, 100))
    assert metrics.RATELIMIT_REJECTED.value(route="search", scope="user") == before + 1
