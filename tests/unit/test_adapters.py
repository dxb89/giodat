"""Adapters that can be tested without external services."""
import io
import json
import math
import shutil
import socket
import struct
import threading

import pytest
from helpers import make_docx, make_pdf

from giodat.adapters.clamav import ClamdScanner, parse_reply
from giodat.adapters.elastic import ElasticIndex, security_filter
from giodat.adapters.embedder import HashingEmbedder
from giodat.adapters.extractors import LocalExtractor, SandboxedExtractor, SandboxedOcr
from giodat.domain import MIME_DOCX, MIME_PDF, MIME_TEXT, PermanentError


# ------------------------------------------------------------------ clamav
class FakeClamd:
    """Minimal clamd INSTREAM server on localhost."""

    def __init__(self, reply: bytes):
        self.reply = reply
        self.received = b""
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _recv_exact(self, conn, n):
        buf = b""
        while len(buf) < n:
            buf += conn.recv(n - len(buf))
        return buf

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            assert self._recv_exact(conn, 10) == b"zINSTREAM\0"
            while True:
                (size,) = struct.unpack("!L", self._recv_exact(conn, 4))
                if size == 0:
                    break
                self.received += self._recv_exact(conn, size)
            conn.sendall(self.reply)


def test_clamd_clean_stream_is_chunked():
    server = FakeClamd(b"stream: OK\0")
    data = b"a" * 200_000  # > 64 KiB, exercises splitting
    assert ClamdScanner("127.0.0.1", server.port).scan([data[:150_000], data[150_000:]]).clean
    assert server.received == data


def test_clamd_found():
    server = FakeClamd(b"stream: Eicar-Signature FOUND\0")
    result = ClamdScanner("127.0.0.1", server.port).scan([b"x"])
    assert not result.clean and result.signature == "Eicar-Signature"


def test_the_storage_ping_is_bounded_whatever_the_main_clients_limits():
    # stage workers ping storage inside message handling (invariant 2: nothing slow there);
    # the main client waits up to 30 s and retries 5 times, the ping client doesn't
    from giodat.adapters.s3 import S3ObjectStore

    store = S3ObjectStore("http://127.0.0.1:9", "http://127.0.0.1:9", "key", "secret", "us-east-1")
    cfg = store.ping_client.meta.config
    assert (cfg.connect_timeout, cfg.read_timeout) == (2, 2)
    assert cfg.retries["total_max_attempts"] == 1


def test_clamd_ping_answers_pong_and_fails_when_clamd_is_away():
    # the scan stage's outage check asks clamd itself whether it's up
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    seen = []

    def serve():
        conn, _ = srv.accept()
        with conn:
            seen.append(conn.recv(16))
            conn.sendall(b"PONG\0")

    threading.Thread(target=serve, daemon=True).start()
    ClamdScanner("127.0.0.1", port).ping(2.0)
    assert seen == [b"zPING\0"]
    srv.close()
    with pytest.raises(OSError):
        ClamdScanner("127.0.0.1", port).ping(0.5)  # nothing listens there now


def test_clamd_errors():
    # a size refusal is the same on every retry: a verdict about the file, not an outage
    result = parse_reply("INSTREAM size limit exceeded. ERROR")
    assert result.too_large and not result.clean
    with pytest.raises(RuntimeError):  # anything else is retried
        parse_reply("Can't allocate memory ERROR")
    with pytest.raises(RuntimeError):
        parse_reply("gibberish")


# ------------------------------------------------------------------ extractors
def test_local_extractor_pdf():
    res = LocalExtractor().extract(make_pdf(["Hello PDF", "Second page"]), MIME_PDF)
    assert len(res.pages) == 2 and "Hello PDF" in res.pages[0] and "Second" in res.pages[1]


def test_local_extractor_docx_includes_tables():
    import io

    import docx
    d = docx.Document()
    d.add_paragraph("Intro paragraph")
    t = d.add_table(rows=1, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Region", "EMEA"
    buf = io.BytesIO()
    d.save(buf)
    res = LocalExtractor().extract(buf.getvalue(), MIME_DOCX)
    assert "Intro paragraph" in res.pages[0] and "Region | EMEA" in res.pages[0]


def test_local_extractor_text_form_feed_pages():
    assert LocalExtractor().extract(b"one\ftwo", MIME_TEXT).pages == ["one", "two"]


def test_local_extractor_corrupt_is_permanent():
    with pytest.raises(PermanentError):
        LocalExtractor().extract(b"%PDF-1.4 garbage", MIME_PDF)
    with pytest.raises(PermanentError):
        LocalExtractor().extract(b"PK\x03\x04junk", MIME_DOCX)


def test_sandboxed_extractor_roundtrip():
    res = SandboxedExtractor(timeout_s=30).extract(make_docx(["sandboxed hello"]), MIME_DOCX)
    assert "sandboxed hello" in res.pages[0]


def test_sandboxed_extractor_propagates_permanent_errors():
    with pytest.raises(PermanentError, match="corrupt"):
        SandboxedExtractor(timeout_s=30).extract(b"%PDF-1.4 garbage", MIME_PDF)


def test_sandboxed_extractor_memory_limit():
    # a 40 MB document can't be decoded within a 48 MB address-space limit:
    # the child must die and surface as a clean PermanentError, not hang or OOM the worker
    with pytest.raises(PermanentError, match="resource limit|memory"):
        SandboxedExtractor(timeout_s=30, mem_bytes=48 * 1024 * 1024).extract(b"word " * 8_000_000, MIME_TEXT)


@pytest.fixture(params=["unix", "tcp"])
def extractor_socket(request):
    """The `extractor` service, as compose runs it (a Unix socket on a shared volume; a short path: AF_UNIX allows
    ~100 bytes) and as Kubernetes does (TCP, its own pod: DESIGN_LOG 28). Yields the address workers are given."""
    import tempfile

    from giodat.adapters.extractors import extractor_server

    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        listen = f"{d}/x.sock" if request.param == "unix" else "tcp://127.0.0.1:0"  # port 0: any free one
        server = extractor_server(listen, max_timeout_s=30, mem_bytes=1 << 30)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        yield listen if request.param == "unix" else f"tcp://127.0.0.1:{server.socket.getsockname()[1]}"
        server.shutdown()
        server.server_close()


def test_extractor_ping_reaches_the_service_without_disturbing_it(extractor_socket):
    sandbox = SandboxedExtractor(timeout_s=30, socket_path=extractor_socket)
    sandbox.ping(2.0)
    res = sandbox.extract(make_docx(["still serving"]), MIME_DOCX)  # an empty probe left it working
    assert "still serving" in " ".join(res.pages)
    gone = extractor_socket + ".gone" if extractor_socket.startswith("/") else "tcp://127.0.0.1:1"
    with pytest.raises(OSError):
        SandboxedExtractor(timeout_s=30, socket_path=gone).ping(0.5)


def test_a_worker_refuses_port_zero_which_only_a_server_may_ask_for():
    # port 0 means "any free port" to a server; a worker given it would fail every extraction instead of at start
    with pytest.raises(ValueError, match="EXTRACT_SOCKET"):
        SandboxedExtractor(timeout_s=30, socket_path="tcp://extractor:0")


@pytest.mark.parametrize("bad", ["tcp://extractor", "tcp://:9000", "tcp://extractor:port", "tcp://extractor:70000",
                                 "http://extractor:9000", "relative/x.sock"])
def test_a_malformed_extractor_address_is_refused_at_startup(bad):
    # the worker and the extractor both read it once at start: a typo must stop them, not every extraction
    from giodat.adapters.extractors import extractor_server

    with pytest.raises(ValueError, match="EXTRACT_SOCKET"):
        SandboxedExtractor(timeout_s=30, socket_path=bad)
    with pytest.raises(ValueError, match="EXTRACT_SOCKET"):
        extractor_server(bad, max_timeout_s=30, mem_bytes=1 << 30)


def test_extractor_service_roundtrip(extractor_socket):
    res = SandboxedExtractor(timeout_s=30, socket_path=extractor_socket).extract(make_docx(["remote hello"]), MIME_DOCX)
    assert "remote hello" in res.pages[0]
    with pytest.raises(PermanentError, match="corrupt"):  # a verdict about the file: not retried
        SandboxedExtractor(timeout_s=30, socket_path=extractor_socket).extract(b"%PDF-1.4 garbage", MIME_PDF)
    with pytest.raises(PermanentError, match="ocr failed"):
        SandboxedOcr(timeout_s=30, socket_path=extractor_socket).ocr(b"%PDF-1.4 garbage", MIME_PDF, [0], timeout_s=5)


@pytest.mark.parametrize("concurrency", [1, 2])
def test_extractor_service_runs_up_to_its_concurrency_and_sheds_the_rest(monkeypatch, concurrency):
    # two extract workers share one extractor; each sandbox run takes 2.5 s here
    import tempfile
    import time
    from concurrent.futures import ThreadPoolExecutor

    from giodat.adapters import extractors

    def slow(request, data, timeout_s, mem_bytes):
        time.sleep(2.5)
        return {"pages": ["done"], "metadata": {}}

    monkeypatch.setattr(extractors, "_run_sandboxed", slow)
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        server = extractors.extractor_server(f"{d}/x.sock", max_timeout_s=1, mem_bytes=1 << 30,
                                             concurrency=concurrency)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = SandboxedExtractor(timeout_s=1, socket_path=f"{d}/x.sock")

            def call(_):
                try:
                    return client.extract(b"x", MIME_TEXT).pages
                except extractors.ExtractorBusy:
                    return "busy"

            started = time.monotonic()
            with ThreadPoolExecutor(2) as pool:
                results = sorted(map(str, pool.map(call, range(2))))
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
            server.server_close()
    if concurrency == 2:
        assert results == ["['done']", "['done']"] and elapsed < 4  # in parallel
    else:
        assert results == ["['done']", "busy"]  # no slot within one extraction's limit: retried later
    assert not issubclass(extractors.ExtractorBusy, PermanentError)


def test_extractor_service_down_is_retried_not_failed(tmp_path):
    with pytest.raises(OSError) as err:  # anything but PermanentError: the stage runner retries it
        SandboxedExtractor(socket_path=str(tmp_path / "none.sock")).extract(b"x", MIME_TEXT)
    assert not isinstance(err.value, PermanentError)


def test_sandbox_timeout_kills_the_tools_it_started_too(tmp_path, monkeypatch):
    # the child starts a long-running tool (like pdftoppm/tesseract) and hangs: the timeout
    # must kill the whole process group, not just the Python child, and return right away
    import os
    import time

    from giodat.adapters import extractors

    marker = tmp_path / "pid"
    child = ("import subprocess, sys, time; "
             f"p = subprocess.Popen(['sleep', '60']); open({str(marker)!r}, 'w').write(str(p.pid)); "
             "time.sleep(60)")
    real_popen = extractors.subprocess.Popen

    def popen(args, **kw):
        return real_popen([args[0], "-c", child], **kw)

    monkeypatch.setattr(extractors.subprocess, "Popen", popen)
    started = time.monotonic()
    with pytest.raises(PermanentError, match="timed out"):
        extractors._run_sandboxed({"op": "extract", "mime": MIME_TEXT}, b"", timeout_s=2, mem_bytes=1 << 30)
    # a surviving tool holds the output pipes open: the worker would wait for it (here 60 s)
    assert time.monotonic() - started < 10
    pid = int(marker.read_text())
    for _ in range(50):  # killed: gone, or a zombie until init reaps it
        try:
            os.kill(pid, 0)
            with open(f"/proc/{pid}/stat") as f:
                if f.read().split(") ")[1][0] == "Z":
                    break
        except (ProcessLookupError, FileNotFoundError):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the grandchild survived the timeout")


def test_sandboxed_ocr_runs_poppler_in_the_sandbox():
    # pdf2image/poppler rejecting a hostile PDF comes back as a PermanentError from the child
    with pytest.raises(PermanentError, match="ocr failed"):
        SandboxedOcr(timeout_s=30).ocr(b"%PDF-1.4 garbage", MIME_PDF, [0])


@pytest.mark.skipif(not shutil.which("tesseract") or not shutil.which("pdftoppm"), reason="needs tesseract + poppler")
def test_sandboxed_ocr_reads_a_scanned_page():
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1200, 300), "white")
    ImageDraw.Draw(img).text((40, 100), "INVOICE TOTAL", fill="black", font=ImageFont.load_default(size=80))
    buf = io.BytesIO()
    img.save(buf, "PDF")
    assert "INVOICE" in SandboxedOcr(timeout_s=60).ocr(buf.getvalue(), MIME_PDF, [0])[0].upper()


# ------------------------------------------------------------------ embedder
def test_hashing_embedder_properties():
    e = HashingEmbedder(128)
    a, b, c, empty = e.embed(["kafka consumer groups", "kafka consumer group", "banana bread recipe", ""])
    assert len(a) == 128
    assert math.isclose(sum(x * x for x in a), 1.0, rel_tol=1e-9)
    cos = lambda u, v: sum(x * y for x, y in zip(u, v, strict=True))  # noqa: E731
    assert cos(a, b) > cos(a, c)
    assert e.embed(["kafka consumer groups"])[0] == a  # deterministic
    assert any(empty)  # never a zero vector (ES cosine rejects those)


# ------------------------------------------------------------------ elasticsearch
class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class FakeSession:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def post(self, url, data=None, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "data": data, "headers": headers, "params": params})
        return FakeResponse(self.reply)


from giodat.ports import FacetBucket  # noqa: E402

FILTERS = {"tenant_id": "acme", "principal": "alice"}


def test_es_requests_carry_the_services_credentials_when_given():
    import requests
    def auth_header(index):
        return index.http.prepare_request(requests.Request("GET", "http://es:9200/chunks")).headers.get("Authorization")
    assert auth_header(ElasticIndex("http://es:9200", "chunks", auth=("giodat-search", "pw"))) == \
        "Basic Z2lvZGF0LXNlYXJjaDpwdw=="                              # base64("giodat-search:pw")
    assert auth_header(ElasticIndex("http://es:9200", "chunks")) is None   # security off: no header


def test_every_elasticsearch_client_the_container_builds_carries_the_credentials(monkeypatch):
    # the app's index and a reindex target alike (a target without them gets 401 on a secured cluster)
    from giodat.bootstrap import Container
    from giodat.config import Settings
    monkeypatch.setenv("ES_USERNAME", "giodat-admin")
    monkeypatch.setenv("ES_PASSWORD", "x" * 32)
    c = Container(Settings.from_env())
    assert c.index.http.auth == ("giodat-admin", "x" * 32)
    target = c.elastic_index("chunks-v9", route_by_tenant=True)
    assert target.http.auth == ("giodat-admin", "x" * 32) and target.alias == "chunks-v9" and target.route_by_tenant


def test_elasticsearch_clients_trust_the_configured_ca(monkeypatch, tmp_path):
    # TLS with a private CA (ECK's): verify against it; never verify=False
    from giodat.bootstrap import Container
    from giodat.config import Settings
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    monkeypatch.setenv("ES_CA_CERT", str(ca))
    c = Container(Settings.from_env())
    assert c.index.http.verify == str(ca) and c.elastic_index("chunks-v9", False).http.verify == str(ca)
    monkeypatch.delenv("ES_CA_CERT")
    assert Container(Settings.from_env()).index.http.verify is True   # the system's CAs


def test_kafka_clients_get_the_security_settings(monkeypatch):
    # every client the container builds (publisher and consumers) logs in the same way
    import sys
    import types
    seen = []

    class Fake:
        def __init__(self, conf):
            seen.append(conf)

        def subscribe(self, *a, **k):
            pass
        def produce(self, *a, **k):
            pass

        def poll(self, *a):
            pass

        def list_topics(self, timeout):
            seen.append("metadata")
    admin = types.SimpleNamespace(AdminClient=Fake)
    kafka = types.SimpleNamespace(Producer=Fake, Consumer=Fake, admin=admin)
    monkeypatch.setitem(sys.modules, "confluent_kafka", kafka)
    monkeypatch.setitem(sys.modules, "confluent_kafka.admin", admin)
    from giodat.adapters.kafka import KafkaConsumer, KafkaPublisher
    security = {"security.protocol": "SASL_SSL", "sasl.username": "giodat-scan"}
    pub = KafkaPublisher("kafka:9093", security)
    pub.ping(1)                          # a ping makes no producer: no idempotence PID, no write rights needed
    assert seen[-1] == "metadata" and not any(isinstance(c, dict) and c.get("enable.idempotence") for c in seen)
    pub.publish("files.dlq", "k", {})    # the producer comes with the first publish
    assert any(isinstance(c, dict) and c.get("enable.idempotence") for c in seen)
    KafkaConsumer("kafka:9093", "giodat-scan", ["files.uploaded"], security=security)
    assert all(conf["security.protocol"] == "SASL_SSL" and conf["sasl.username"] == "giodat-scan"
               for conf in seen if isinstance(conf, dict))


def test_es_bulk_ndjson():
    s = FakeSession({"errors": False, "items": []})
    ElasticIndex("http://es:9200/", "chunks", session=s).bulk_index([{"_id": "a:1:0", "text": "hi"}])
    call = s.calls[0]
    assert call["url"] == "http://es:9200/_bulk"
    lines = call["data"].strip().split("\n")
    assert json.loads(lines[0]) == {"index": {"_index": "chunks", "_id": "a:1:0"}}
    assert json.loads(lines[1]) == {"text": "hi"}  # _id stripped from source
    assert call["headers"]["Content-Type"] == "application/x-ndjson"


def test_es_bulk_mapping_error_is_permanent_and_429_is_transient():
    bad = {"errors": True, "items": [{"index": {"status": 400, "error": {"type": "mapper_parsing_exception"}}}]}
    with pytest.raises(PermanentError):
        ElasticIndex("http://es", "c", session=FakeSession(bad)).bulk_index([{"_id": "x"}])
    busy = {"errors": True, "items": [{"index": {"status": 429, "error": {"type": "es_rejected"}}}]}
    with pytest.raises(RuntimeError):
        ElasticIndex("http://es", "c", session=FakeSession(busy)).bulk_index([{"_id": "x"}])


def test_es_lexical_applies_security_filter_and_parses_highlight():
    reply = {"hits": {"hits": [{"_id": "f:1:0", "_score": 2.5, "_source": {"file_id": "f"},
                                "highlight": {"text": ["<em>kafka</em> rocks"]}}]}}
    s = FakeSession(reply)
    hits = ElasticIndex("http://es", "chunks", session=s).lexical("kafka", FILTERS, 5)
    body = json.loads(s.calls[0]["data"])
    assert body["query"]["bool"]["filter"] == security_filter(FILTERS)
    assert body["_source"] == {"excludes": ["embedding"]}
    assert hits[0].source["highlight"] == "<em>kafka</em> rocks" and hits[0].score == 2.5
    # one oversized chunk (no whitespace) must not fail every search that finds it (ES 400 on the stack)
    assert body["highlight"]["max_analyzed_offset"] == 1_000_000


def test_es_knn_prefilters():
    s = FakeSession({"hits": {"hits": []}})
    ElasticIndex("http://es", "chunks", session=s).knn([0.1, 0.2], FILTERS, 7)
    knn = json.loads(s.calls[0]["data"])["knn"]
    assert knn["k"] == 7 and knn["num_candidates"] == 100
    assert knn["filter"]["bool"]["filter"] == security_filter(FILTERS)


def test_es_delete_older_versions():
    s = FakeSession({"deleted": 3})
    ElasticIndex("http://es", "chunks", session=s).delete_file("f", below_version=2)
    body = json.loads(s.calls[-1]["data"])
    assert {"range": {"version": {"lt": 2}}} in body["query"]["bool"]["filter"]
    assert s.calls[-1]["url"].endswith("/chunks/_delete_by_query")


# ------------------------------------------------------------------ s3 checksum parsing
def test_full_object_sha256():
    import base64
    import hashlib

    from giodat.adapters.s3 import full_object_sha256
    digest = hashlib.sha256(b"abc").digest()
    b64 = base64.b64encode(digest).decode()
    assert full_object_sha256({"ChecksumSHA256": b64}) == digest.hex()
    assert full_object_sha256({"ChecksumSHA256": b64, "ChecksumType": "FULL_OBJECT"}) == digest.hex()
    # multipart composite checksum (hash of part hashes): can't compare -> stream instead
    assert full_object_sha256({"ChecksumSHA256": b64 + "-3"}) is None
    assert full_object_sha256({"ChecksumSHA256": b64, "ChecksumType": "COMPOSITE"}) is None
    assert full_object_sha256({}) is None


def test_es_search_uses_short_timeout_client_and_server_side():
    s = FakeSession({"hits": {"hits": []}})
    idx = ElasticIndex("http://es", "chunks", session=s, timeout=30, search_timeout=2)
    idx.lexical("x", FILTERS, 5)
    assert json.loads(s.calls[0]["data"])["timeout"] == "1500ms"


def test_es_bulk_uses_long_timeout():
    calls = []

    class S(FakeSession):
        def post(self, url, data=None, headers=None, params=None, timeout=None):
            calls.append(timeout)
            return FakeResponse({"errors": False, "items": []})
    ElasticIndex("http://es", "c", session=S(None), timeout=30, search_timeout=2).bulk_index([{"_id": "a"}])
    assert calls == [30]


def test_es_bulk_splits_into_batches():
    s = FakeSession({"errors": False, "items": []})
    idx = ElasticIndex("http://es", "c", session=s)
    idx.bulk_index([{"_id": str(i), "text": "x"} for i in range(1201)])
    sizes = [len(call["data"].strip().split("\n")) // 2 for call in s.calls]
    assert sizes == [500, 500, 201]


def test_es_lexical_collapses_by_file():
    s = FakeSession({"hits": {"hits": []}})
    ElasticIndex("http://es", "chunks", session=s).lexical("x", FILTERS, 5)
    assert json.loads(s.calls[0]["data"])["collapse"] == {"field": "file_id"}


def test_mapping_pins_hnsw_options():
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "es", "chunks-index.json")
    emb = json.load(open(path))["mappings"]["properties"]["embedding"]
    assert emb["index_options"] == {"type": "int8_hnsw", "m": 16, "ef_construction": 100}


def test_es_set_acl_update_by_query():
    s = FakeSession({"updated": 2})
    ElasticIndex("http://es", "chunks", session=s).set_acl("f1", ["bob"])
    body = json.loads(s.calls[-1]["data"])
    assert s.calls[-1]["url"].endswith("/chunks/_update_by_query")
    assert body["script"]["params"] == {"acl": ["bob"]}
    assert body["query"]["bool"]["filter"] == [{"term": {"file_id": "f1"}}]


# ------------------------------------------------------------------ ES filters / facets / versions
def test_es_query_filters_build_from_user_filters():
    from giodat.adapters.elastic import query_filters
    f = query_filters({"tenant_id": "acme", "principal": "alice", "mime": ["application/pdf"],
                       "not_owner_id": "alice", "created_from": "2026-01-01T00:00:00+00:00"})
    assert f[:2] == security_filter({"tenant_id": "acme", "principal": "alice"})
    assert {"terms": {"mime": ["application/pdf"]}} in f
    assert {"bool": {"must_not": [{"term": {"owner_id": "alice"}}]}} in f
    assert {"range": {"created_at": {"gte": "2026-01-01T00:00:00+00:00"}}} in f


def test_es_facets_request_and_parsing():
    ids = {"buckets": [{"key": "f1", "doc_count": 5}, {"key": "f2", "doc_count": 4}]}
    reply = {"aggregations": {
        "mime": {"buckets": [{"key": "application/pdf", "doc_count": 9, "files": {"value": 2}, "ids": ids}]},
        "owner_id": {"buckets": [{"key": "alice", "doc_count": 9, "files": {"value": 2}, "ids": ids}]}}}
    s = FakeSession(reply)
    out = ElasticIndex("http://es", "chunks", session=s).facets("kraken", FILTERS, size=5, files_per_bucket=50)
    assert out == {"mime": [FacetBucket("application/pdf", 2, ("f1", "f2"))],  # files, not chunks
                   "owner_id": [FacetBucket("alice", 2, ("f1", "f2"))]}
    body = json.loads(s.calls[0]["data"])
    assert body["size"] == 0 and body["aggs"]["mime"]["terms"] == {"field": "mime", "size": 5}
    assert body["aggs"]["mime"]["aggs"]["files"] == {"cardinality": {"field": "file_id"}}
    assert body["aggs"]["mime"]["aggs"]["ids"] == {"terms": {"field": "file_id", "size": 50}}


def test_es_delete_single_version():
    s = FakeSession({"deleted": 1})
    ElasticIndex("http://es", "chunks", session=s).delete_file("f", version=3)
    assert {"term": {"version": 3}} in json.loads(s.calls[-1]["data"])["query"]["bool"]["filter"]


def test_mapping_has_mime_keyword():
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "es", "chunks-index.json")
    assert json.load(open(path))["mappings"]["properties"]["mime"] == {"type": "keyword"}


def test_es_routes_by_tenant_only_when_enabled():
    doc = {"_id": "a:1:0", "tenant_id": "acme", "text": "hi"}
    for routed in (False, True):
        s = FakeSession({"errors": False, "items": [], "hits": {"hits": []},
                         "aggregations": {"mime": {"buckets": []}, "owner_id": {"buckets": []}}})
        idx = ElasticIndex("http://es", "chunks", session=s, route_by_tenant=routed)
        idx.bulk_index([doc])
        idx.lexical("x", FILTERS, 5)
        idx.knn([0.1], FILTERS, 5)
        idx.facets("x", FILTERS)
        action = json.loads(s.calls[0]["data"].split("\n")[0])["index"]
        assert action.get("routing") == ("acme" if routed else None)
        for call in s.calls[1:]:
            assert call["params"] == ({"routing": "acme"} if routed else {})


def test_es_by_query_ops_refresh_first_and_retry_on_conflicts():
    # by-query ops only see refreshed chunks: without a refresh, a share made right after
    # indexing updated nothing ({"total": 0}) and the sharee never found the file
    for op in (lambda i: i.set_acl("f1", ["bob"]), lambda i: i.delete_file("f1")):
        s = FakeSession({"updated": 1, "deleted": 1})
        op(ElasticIndex("http://es", "chunks", session=s))
        assert s.calls[0]["url"] == "http://es/chunks/_refresh" and s.calls[0]["data"] is None  # no body allowed
        assert s.calls[1]["params"] == {"conflicts": "proceed", "refresh": "true"}
        with pytest.raises(RuntimeError, match="version conflicts"):  # skipped chunks: retry, don't drop
            op(ElasticIndex("http://es", "chunks", session=FakeSession({"version_conflicts": 2})))


def test_s3_event_adapter_refuses_to_commit_an_undelivered_event(monkeypatch):
    import importlib.util
    import sys
    import types
    from pathlib import Path

    # the image generates filer_pb2 and installs confluent_kafka; neither is needed for forward()
    monkeypatch.setitem(sys.modules, "filer_pb2", types.ModuleType("filer_pb2"))
    kafka = types.ModuleType("confluent_kafka")
    kafka.__dict__.update(Consumer=object, Producer=object)
    monkeypatch.setitem(sys.modules, "confluent_kafka", kafka)
    spec = importlib.util.spec_from_file_location("s3_event_adapter", Path(__file__).parents[2] / "adapter/adapter.py")
    assert spec and spec.loader
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)

    class FakeProducer:
        def __init__(self, left: int, err: str | None):
            self.left, self.err, self.sent = left, err, []

        def produce(self, topic, key, value, on_delivery):
            self.sent.append((topic, key))
            on_delivery(self.err, None)

        def flush(self, timeout):
            return self.left

    ok = FakeProducer(0, None)
    adapter.forward(ok, "/buckets/b/k", {"x": 1})
    assert ok.sent == [(adapter.OUT_TOPIC, b"/buckets/b/k")]
    for bad in (FakeProducer(1, None), FakeProducer(0, "broker down")):
        with pytest.raises(RuntimeError, match="could not forward"):
            adapter.forward(bad, "/buckets/b/k", {"x": 1})


# ------------------------------------------------------------------ embedding service
class TeiSession:
    """text-embeddings-inference's /embed and /info (shapes as served by cpu-1.9.4)."""

    def __init__(self, dims=4, model="intfloat/multilingual-e5-small"):
        self.dims, self.model, self.calls = dims, model, []

    def post(self, url, json, timeout=None):
        self.calls.append((url, json, timeout))
        return FakeResponse([[0.5] * self.dims for _ in json["inputs"]])

    def get(self, url, timeout=None):
        self.calls.append((url, None, timeout))
        return FakeResponse({"model_id": self.model, "max_client_batch_size": 32})


def test_http_embedder_prefixes_batches_and_checks_dims():
    from giodat.adapters.embedder import HttpEmbedder

    s = TeiSession()
    e = HttpEmbedder("http://tei:80/", "intfloat/multilingual-e5-small", 4, "query: ", "passage: ",
                     timeout=60, query_timeout=2, session=s)
    assert len(e.embed([f"t{i}" for i in range(20)])) == 20
    assert [len(body["inputs"]) for _, body, _ in s.calls] == [8, 8, 4]  # small batches: queries don't wait long
    url, body, timeout = s.calls[0]
    assert url == "http://tei:80/embed" and body["inputs"][0] == "passage: t0" and timeout == 60
    assert body["truncate"] is True and body["normalize"] is True
    e.embed(["kafka"], kind="query")
    assert s.calls[-1][1:] == ({"inputs": ["query: kafka"], "normalize": True, "truncate": True}, 2)
    with pytest.raises(RuntimeError, match="expected 1 of 8"):
        HttpEmbedder("http://tei", "m", 8, session=TeiSession(dims=4)).embed(["x"])


def test_http_embedder_readiness_checks_the_served_model():
    from giodat.adapters.embedder import HttpEmbedder

    s = TeiSession()
    HttpEmbedder("http://tei", "intfloat/multilingual-e5-small", 4, session=s).ping(1)
    assert s.calls[-1][0] == "http://tei/info"
    with pytest.raises(RuntimeError, match="runs other/model, EMBEDDING_MODEL says"):
        HttpEmbedder("http://tei", "intfloat/multilingual-e5-small", 4, session=TeiSession(model="other/model")).ping(1)


def test_es_reports_the_model_its_vectors_came_from():
    class S:
        def __init__(self, body):
            self.body = body

        def get(self, url, timeout=None):
            assert url == "http://es/chunks/_mapping"
            return FakeResponse(self.body)

    meta = {"mappings": {"_meta": {"embedding_model": "intfloat/multilingual-e5-small"}}}
    assert ElasticIndex("http://es", "chunks", session=S({"chunks-v3": meta})).embedding_model() \
        == "intfloat/multilingual-e5-small"
    assert ElasticIndex("http://es", "chunks", session=S({"chunks-v1": {"mappings": {}}})).embedding_model() \
        == "hashing"  # built before models were recorded
    assert ElasticIndex("http://es", "chunks", session=S({"a": meta, "b": {"mappings": {}}})).embedding_model() \
        .startswith("mixed")


def test_embedder_settings_are_validated():
    from dataclasses import replace

    from giodat.config import Settings

    with pytest.raises(ValueError, match="EMBEDDING_URL"):
        replace(Settings(), embedder="http")
    with pytest.raises(ValueError, match="unknown"):
        replace(Settings(), embedder="sentence-transformers")  # removed: the model runs as a service


def test_embedder_settings_come_from_the_environment(monkeypatch):
    from giodat.config import Settings

    for k, v in {"EMBEDDER": "http", "EMBEDDING_URL": "http://tei", "EMBEDDING_DIMS": "768", "EMBEDDING_MODEL": "m",
                 "EMBEDDING_QUERY_PREFIX": "query: ", "EMBEDDING_QUERY_TIMEOUT_S": "1.5"}.items():
        monkeypatch.setenv(k, v)
    s = Settings.from_env()
    assert (s.embedder, s.embedding_url, s.embedding_dims, s.embedding_model, s.embedding_query_prefix,
            s.embedding_query_timeout_s, s.embedding_timeout_s) == ("http", "http://tei", 768, "m", "query: ", 1.5, 60)


def test_a_pdf_over_max_pages_is_counted_not_extracted():
    # extracting every page of a 5,000-page PDF runs out the timeout ("timed out" instead of
    # "too many pages"); counting them is cheap
    pdf = make_pdf(["one", "two", "three"])
    res = LocalExtractor().extract(pdf, MIME_PDF, max_pages=2)
    assert res.pages == [] and res.page_count == 3
    assert LocalExtractor().extract(pdf, MIME_PDF, max_pages=3).pages[0].strip() == "one"
    sandboxed = SandboxedExtractor(timeout_s=30).extract(pdf, MIME_PDF, max_pages=2)  # through the child
    assert (sandboxed.pages, sandboxed.page_count) == ([], 3)


def test_extractor_limits_come_from_the_environment(monkeypatch):
    from giodat.config import Settings

    monkeypatch.setenv("EXTRACT_TIMEOUT_S", "120")
    monkeypatch.setenv("OCR_BUDGET_S", "300")  # + EXTRACT_TIMEOUT_S must stay below STUCK_AFTER_S
    monkeypatch.setenv("EXTRACT_MEM_BYTES", str(2 << 30))
    s = Settings.from_env()
    assert (s.extract_timeout_s, s.extract_mem_bytes) == (120, 2 << 30)


def test_the_s3_event_adapter_logs_in_to_kafka_as_giodat_does(monkeypatch, tmp_path):
    # two deployables, one rule (CLAUDE.md "one owner per shared value": kept in both and checked)
    import importlib.util
    import sys
    import types
    from pathlib import Path

    from giodat.config import Settings
    monkeypatch.setitem(sys.modules, "filer_pb2", types.ModuleType("filer_pb2"))
    kafka = types.ModuleType("confluent_kafka")
    kafka.__dict__.update(Consumer=object, Producer=object)
    monkeypatch.setitem(sys.modules, "confluent_kafka", kafka)
    spec = importlib.util.spec_from_file_location("s3_event_adapter", Path(__file__).parents[2] / "adapter/adapter.py")
    assert spec and spec.loader
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    ca = tmp_path / "ca.crt"
    ca.write_text("ca")
    for env in ({}, {"KAFKA_SECURITY_PROTOCOL": "SASL_SSL", "KAFKA_USERNAME": "giodat-adapter",
                     "KAFKA_PASSWORD": "pw" * 16, "KAFKA_CA_CERT": str(ca)}):
        for k in ("KAFKA_SECURITY_PROTOCOL", "KAFKA_USERNAME", "KAFKA_PASSWORD", "KAFKA_CA_CERT"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert adapter.kafka_security() == Settings.from_env().kafka_client_config(), env


def test_the_file_billing_provider_writes_one_line_per_report_and_skips_a_repeated_key(tmp_path):
    import json

    from giodat.adapters.billing_file import FileBillingProvider
    path = tmp_path / "billing" / "reports.jsonl"
    p = FileBillingProvider(str(path))
    p.report("cus_1", "2026-11", "seats", "3", "acme:2026-11:seats")
    p.report("cus_1", "2026-11", "seats", "3", "acme:2026-11:seats")      # a retry: no second line
    p.report("cus_1", "2026-11", "storage", "1.500", "acme:2026-11:storage")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["meter"], r["quantity"]) for r in lines] == [("seats", "3"), ("storage", "1.500")]
