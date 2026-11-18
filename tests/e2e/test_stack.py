"""End-to-end tests against the docker compose stack.

    docker compose up -d --build
    E2E_API_URL=http://localhost:8000 pytest tests/e2e -m e2e

Real SeaweedFS presigned uploads, Kafka, Postgres, ClamAV, the sandboxed
extractor and Elasticsearch. Run from the host: presigned URLs are signed for
localhost:8333.
"""
import hashlib
import os
import random
import time
import uuid

import pytest
import requests
from helpers import make_docx, make_pdf

API = os.environ.get("E2E_API_URL", "")
# must match the compose stack's JWT settings
JWT_SECRET = os.environ.get("E2E_JWT_SECRET", "dev-only-secret-change-me-0123456789abcdef")
pytestmark = [pytest.mark.e2e, pytest.mark.skipif(not API, reason="set E2E_API_URL to run e2e tests")]

TERMINAL = {"indexed", "rejected", "failed", "expired", "deleted"}
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
MIMES = {"pdf": "application/pdf", "txt": "text/plain",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def make_token(user, tenant, ttl=600, email=None, name=None, roles=None):
    import jwt
    now = int(time.time())
    claims = {"sub": user, "tenant_id": tenant, "iss": "giodat-dev", "aud": "giodat",
              "iat": now, "exp": now + ttl}
    if email:
        claims["email"], claims["email_verified"] = email, True
    if name:
        claims["name"] = name
    if roles:
        claims["roles"] = list(roles)
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256")


class Client:
    def __init__(self, user=None, tenant=None, email=None, name=None, roles=None):
        self.user = user or f"u{uuid.uuid4().hex[:12]}"
        self.tenant = tenant or f"t{uuid.uuid4().hex[:12]}"
        self.email = email
        self.h = {"Authorization": f"Bearer {make_token(self.user, self.tenant, email=email, name=name, roles=roles)}"}

    def call(self, method, path, **kw):
        return requests.request(method, API + path, headers={**self.h, **kw.pop("headers", {})},
                                timeout=30, **kw)

    def init(self, filename, data, mime=None, sha=None, idem=None):
        body = {"filename": filename, "size": len(data), "mime": mime or MIMES[filename.rsplit(".", 1)[1]],
                "sha256": sha or hashlib.sha256(data).hexdigest()}
        headers = {"Idempotency-Key": idem} if idem else {}
        r = self.call("POST", "/v1/uploads", json=body, headers=headers)
        assert r.status_code in (200, 201), r.text
        return r.json()

    def put_bytes(self, resp, data):
        up = resp["upload"]
        if up["type"] == "single" and up["method"] == "POST":
            # form fields first, file last (S3 POST policy requirement)
            r = requests.post(up["url"], data=up["fields"],
                              files={"file": ("upload", data, up["fields"]["Content-Type"])}, timeout=60)
            assert r.status_code in (200, 201, 204), r.text
            return
        if up["type"] == "single":
            r = requests.put(up["url"], data=data, headers=up["headers"], timeout=60)
            assert r.status_code in (200, 201), r.text
            return
        size = up["part_size"]
        for p in up["parts"]:
            n = p["n"]
            r = requests.put(p["url"], data=data[(n - 1) * size:n * size], timeout=60)
            assert r.status_code in (200, 201), r.text

    def new_version(self, file_id, filename, data, if_match=None):
        body = {"filename": filename, "size": len(data), "mime": MIMES[filename.rsplit(".", 1)[1]],
                "sha256": hashlib.sha256(data).hexdigest()}
        headers = {"If-Match": str(if_match)} if if_match is not None else {}
        r = self.call("POST", f"/v1/files/{file_id}/versions", json=body, headers=headers)
        assert r.status_code in (200, 201), r.text
        resp = r.json()
        self.put_bytes(resp, data)
        assert self.call("POST", f"/v1/uploads/{file_id}/complete").status_code == 202
        return resp

    def upload(self, filename, data, complete=True, **kw):
        resp = self.init(filename, data, **kw)
        self.put_bytes(resp, data)
        if complete:
            r = self.call("POST", f"/v1/uploads/{resp['file_id']}/complete")
            assert r.status_code == 202, r.text
            body = r.json()
            # verified asynchronously, unless the storage event already finalized it
            assert body.get("verification") == "queued" or body["status"] != "pending", body
        return resp["file_id"]

    def wait(self, file_id, timeout=120, until=TERMINAL):
        deadline = time.time() + timeout
        while time.time() < deadline:
            body = self.call("GET", f"/v1/uploads/{file_id}").json()
            if body["status"] in until:
                return body
            time.sleep(1)
        raise AssertionError(f"{file_id} stuck in {body['status']}")

    def search(self, q, **params):
        r = self.call("GET", "/v1/search", params={"q": q, **params})
        assert r.status_code == 200, r.text
        return r.json()["results"]

    def wait_search(self, q, predicate, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:  # index refresh is ~1s
            results = self.search(q)
            if predicate(results):
                return results
            time.sleep(1)
        raise AssertionError(f"search {q!r} never satisfied predicate; last={results}")


def wait_ready(timeout_s: int = 900) -> None:
    """Until /readyz says "ok" (every dependency answers, the model loaded): the load scripts start right after a
    restart. Stricter than api_up below, which only needs the API to answer."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if requests.get(API + "/readyz", timeout=5).json().get("status") == "ok":
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(5)
    raise SystemExit("the stack never became ready")


def token():
    return "z" + uuid.uuid4().hex[:10]  # unique word so runs don't interfere


@pytest.fixture(scope="module", autouse=True)
def api_up():
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            if requests.get(API + "/readyz", timeout=2).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    pytest.fail(f"API not reachable at {API}")


def test_txt_lifecycle_upload_search_download_delete():
    c, t = Client(), token()
    data = f"quarterly planning notes about {t} and kafka".encode()
    fid = c.upload("notes.txt", data)
    assert c.wait(fid)["status"] == "indexed"

    results = c.wait_search(t, lambda r: r and r[0]["file_id"] == fid)
    assert results[0]["filename"] == "notes.txt"

    url = c.call("GET", f"/v1/files/{fid}/download").json()["url"]
    assert url.startswith("http://localhost:8334/")  # separate download origin
    dl = requests.get(url, timeout=30)
    assert dl.status_code == 200 and dl.content == data
    assert dl.headers["Content-Disposition"].startswith("attachment")
    assert dl.headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in dl.headers["Content-Security-Policy"]

    assert c.call("DELETE", f"/v1/files/{fid}").status_code == 202
    c.wait_search(t, lambda r: all(x["file_id"] != fid for x in r))
    assert c.call("GET", f"/v1/files/{fid}/download").status_code == 404  # deleted = gone


@pytest.mark.parametrize("filename", ["report.pdf", "memo.docx"])
def test_pdf_and_docx(filename):
    c, t = Client(), token()
    data = make_pdf([f"pdf body {t}"]) if filename.endswith("pdf") else make_docx([f"docx body {t}"])
    fid = c.upload(filename, data)
    assert c.wait(fid)["status"] == "indexed"
    c.wait_search(t, lambda r: r and r[0]["file_id"] == fid)


def test_multipart_upload():
    c, t = Client(), token()
    # ~9 MB -> multipart (threshold 8 MiB, 5 MiB parts); mostly whitespace keeps indexing fast
    data = f"start {t} ".encode() + b" " * 9_000_000 + b" the end"
    resp = c.init("big.txt", data)
    assert resp["upload"]["type"] == "multipart" and resp["upload"]["num_parts"] == 2
    c.put_bytes(resp, data)
    assert c.call("POST", f"/v1/uploads/{resp['file_id']}/complete").status_code == 202
    assert c.wait(resp["file_id"])["status"] == "indexed"


def test_storage_event_path_without_complete_call():
    """SeaweedFS -> Kafka -> s3-event-adapter -> finalizer (reconciler as backstop)."""
    c, t = Client(), token()
    fid = c.upload("evented.txt", f"event driven {t}".encode(), complete=False)
    assert c.wait(fid, timeout=90)["status"] == "indexed"


def test_eicar_is_quarantined():
    c = Client()
    fid = c.upload("eicar.txt", EICAR)
    body = c.wait(fid, timeout=180)  # clamd may still be loading signatures
    assert body["status"] == "rejected" and "malware" in body["reason"]


def test_content_type_mismatch_rejected():
    c = Client()
    fid = c.upload("fake.pdf", b"this is plain text, not a pdf at all")
    body = c.wait(fid)
    assert body["status"] == "rejected" and "does not match" in body["reason"]


def test_post_policy_rejects_oversized_upload():
    c = Client()
    declared = b"small"
    resp = c.init("a.txt", declared)
    assert resp["upload"]["method"] == "POST"
    up = resp["upload"]
    r = requests.post(up["url"], data=up["fields"],
                      files={"file": ("upload", declared * 1000, "text/plain")}, timeout=30)
    assert r.status_code >= 400  # EntityTooLarge: never stored
    assert c.call("POST", f"/v1/uploads/{resp['file_id']}/complete").status_code == 400


def test_checksum_mismatch_rejected():
    c = Client()
    data = b"actual bytes"
    resp = c.init("a.txt", data, sha=hashlib.sha256(b"actual byteZ").hexdigest())  # same size
    c.put_bytes(resp, data)
    r = c.call("POST", f"/v1/uploads/{resp['file_id']}/complete")
    # returns before hashing, unless the storage event's finalizer already rejected it (a race)
    assert r.status_code == 202 and r.json()["status"] in ("pending", "rejected"), r.text
    body = c.wait(resp["file_id"])
    assert body["status"] == "rejected" and body["reason"] == "checksum mismatch"


def test_idempotency_and_dedupe():
    c = Client()
    data = f"idempotent {token()}".encode()
    a = c.init("a.txt", data, idem="same-key")
    b = c.init("a.txt", data, idem="same-key")
    assert a["file_id"] == b["file_id"]
    c.put_bytes(a, data)
    c.call("POST", f"/v1/uploads/{a['file_id']}/complete")
    again = c.init("a.txt", data)  # same name, same bytes (a renamed copy is a new file)
    # never a second file. Which answer depends on the finalizer's timing, both legitimate (invariant 13): verified
    # already -> deduplicated; not yet -> your own unfinished upload, resumed with fresh upload instructions
    assert again["file_id"] == a["file_id"]
    assert again.get("deduplicated") or "upload" in again, again


def test_tenant_isolation():
    owner, t = Client(), token()
    intruder = Client(tenant="other" + uuid.uuid4().hex[:6])
    fid = owner.upload("private.txt", f"private {t}".encode())
    owner.wait(fid)
    owner.wait_search(t, lambda r: bool(r))
    assert intruder.call("GET", f"/v1/uploads/{fid}").status_code == 404
    # the same `sub` claiming another tenant is refused before any lookup
    impostor = Client(user=owner.user, tenant=intruder.tenant)
    r = impostor.call("GET", f"/v1/uploads/{fid}")
    assert r.status_code == 403 and r.json()["error"] == "wrong_tenant", r.text
    assert intruder.search(t) == []


def test_complete_responds_fast_for_large_files():
    """complete must not read the object; a 9 MB file should return quickly."""
    c = Client()
    data = f"fast {token()} ".encode() + b" " * 9_000_000
    resp = c.init("big2.txt", data)
    c.put_bytes(resp, data)
    t0 = time.time()
    r = c.call("POST", f"/v1/uploads/{resp['file_id']}/complete")
    assert r.status_code == 202 and time.time() - t0 < 2.0
    assert c.wait(resp["file_id"])["status"] == "indexed"


def test_validation_errors():
    c = Client()
    r = c.call("POST", "/v1/uploads", json={"filename": "x.exe", "size": 1,
                                            "mime": "application/x-msdownload", "sha256": "a" * 64})
    assert r.status_code == 400 and r.json()["error"] == "unsupported_type"
    r = requests.post(API + "/v1/uploads", json={}, timeout=10)
    assert r.status_code == 401


def test_auth_rejects_spoofed_headers_and_bad_tokens():
    spoof = {"X-User-Id": "alice", "X-Tenant-Id": "acme"}
    assert requests.get(API + "/v1/search", params={"q": "x"}, headers=spoof, timeout=10).status_code == 401
    expired = make_token("alice", "acme", ttl=-120)
    r = requests.get(API + "/v1/search", params={"q": "x"},
                     headers={"Authorization": f"Bearer {expired}"}, timeout=10)
    assert r.status_code == 401 and "expired" in r.json()["message"]


def test_search_rate_limit_returns_429():
    # all at once, more than the burst (30 per user): one after another, a slow stack (kind under its CPU cap)
    # answered so slowly that the bucket refilled (a token every 0.5 s) and nothing was limited
    from concurrent.futures import ThreadPoolExecutor
    c = Client()
    with ThreadPoolExecutor(max_workers=20) as pool:
        responses = list(pool.map(lambda _: c.call("GET", "/v1/search", params={"q": "x"}), range(60)))
    codes = [r.status_code for r in responses]
    assert 200 in codes and 429 in codes
    # the per-user limiter's 429, not the IP guard's (all the suite's traffic comes from one forwarded address)
    messages = {r.json().get("message") for r in responses if r.status_code == 429}
    assert any(m.startswith("rate limit exceeded") for m in messages), messages   # the IP guard says otherwise
    # check a 429 we got, not a fresh call: the bucket refills a token every 0.5 s, so
    # any pause before another call (a busy stack) can rightly let it through
    limited = responses[codes.index(429)]
    assert int(limited.headers["Retry-After"]) >= 1 and limited.json()["error"] == "rate_limited"


def test_download_origin_serves_only_clean_bucket():
    assert requests.get("http://localhost:8334/uploads-untrusted/x", timeout=10).status_code == 404
    assert requests.put("http://localhost:8334/uploads-clean/x", data=b"x", timeout=10).status_code in (403, 405)


def test_sharing_by_email_end_to_end():
    tenant, t = "share" + uuid.uuid4().hex[:8], token()
    alice = Client(tenant=tenant, email=f"alice-{t}@acme.test", name="Alice")
    bob = Client(tenant=tenant, email=f"bob-{t}@acme.test", name="Bob")
    assert bob.call("GET", "/v1/me").json()["user"]["email"] == bob.email  # bob signs in once

    fid = alice.upload("plan.txt", f"shared roadmap {t}".encode())
    assert alice.wait(fid)["status"] == "indexed"
    assert bob.search(t) == []

    r = alice.call("POST", f"/v1/files/{fid}/shares", json={"email": f"bob-{t}@acme.test".upper()})
    assert r.status_code == 201, r.text
    hits = bob.wait_search(t, lambda res: bool(res))
    assert hits[0]["file_id"] == fid and hits[0]["owner_name"] == "Alice" and hits[0]["shared"]
    assert bob.call("GET", f"/v1/files/{fid}/download").status_code == 200
    assert bob.call("DELETE", f"/v1/files/{fid}").status_code == 403  # recipients see it but can't delete

    shares = alice.call("GET", f"/v1/files/{fid}/shares").json()["shares"]
    assert [s["user_id"] for s in shares] == [bob.user]
    assert alice.call("DELETE", f"/v1/files/{fid}/shares/{bob.user}").status_code == 200
    bob.wait_search(t, lambda res: res == [])
    assert bob.call("GET", f"/v1/files/{fid}/download").status_code == 404


def test_cannot_share_across_tenants():
    t = token()
    alice = Client(email=f"alice-{t}@a.test")
    outsider = Client(email=f"out-{t}@b.test")
    outsider.call("GET", "/v1/me")
    fid = alice.upload("a.txt", f"cross tenant {t}".encode())
    r = alice.call("POST", f"/v1/files/{fid}/shares", json={"email": outsider.email})
    assert r.status_code == 404


def test_versions_editor_and_restore_end_to_end():
    tenant, t = "ver" + uuid.uuid4().hex[:8], token()
    alice = Client(tenant=tenant, email=f"alice-{t}@v.test", name="Alice")
    bob = Client(tenant=tenant, email=f"bob-{t}@v.test", name="Bob")
    bob.call("GET", "/v1/me")
    fid = alice.upload("spec.txt", f"first draft {t} mentions postgres".encode())
    assert alice.wait(fid)["status"] == "indexed"
    assert alice.call("POST", f"/v1/files/{fid}/shares",
                      json={"email": bob.email, "role": "editor"}).status_code == 201

    v2 = bob.new_version(fid, "spec.txt", f"second draft {t} mentions cassandra".encode(), if_match=1)
    assert v2["version"] == 2
    deadline = time.time() + 120
    while alice.call("GET", f"/v1/files/{fid}/versions").json()["current_version"] != 2:
        assert time.time() < deadline, "v2 never became current"
        time.sleep(1)
    hits = alice.wait_search(f"{t} cassandra", lambda r: bool(r) and r[0]["version"] == 2)
    assert hits[0]["file_id"] == fid

    stale = alice.call("POST", f"/v1/files/{fid}/versions", headers={"If-Match": "1"},
                       json={"filename": "spec.txt", "size": 3, "mime": "text/plain", "sha256": "a" * 64})
    assert stale.status_code == 409

    assert alice.call("POST", f"/v1/files/{fid}/versions/1/restore").status_code == 201
    alice.wait_search(f"{t} postgres", lambda r: bool(r) and r[0]["version"] == 3)


def test_facets_and_filters_end_to_end():
    c, t = Client(), token()
    c.upload("a.txt", f"facet {t} text".encode())
    fid = c.upload("b.pdf", make_pdf([f"facet {t} pdf"]))
    c.wait(fid)
    c.wait_search(t, lambda r: len(r) == 2)
    r = c.call("GET", "/v1/search", params={"q": t, "types": "pdf", "facets": "true"}).json()
    assert [x["filename"] for x in r["results"]] == ["b.pdf"]
    assert {f["value"]: f["count"] for f in r["facets"]["type"]} == {"pdf": 1, "text": 1}


def test_ask_end_to_end():
    c, t = Client(), token()
    fid = c.upload("facts.txt", f"The {t} project launches on 12 March. It is led by Dana.".encode())
    c.wait(fid)
    c.wait_search(t, lambda r: bool(r))
    r = c.call("POST", "/v1/ask", json={"question": f"When does the {t} project launch?"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["grounded"] and body["citations"][0]["file_id"] == fid and "March" in body["answer"]


def test_audit_log_end_to_end():
    tenant = "aud" + uuid.uuid4().hex[:8]
    member = Client(tenant=tenant)
    admin = Client(tenant=tenant, roles=["tenant_admin"])
    fid = member.upload("a.txt", f"audited {token()}".encode())
    member.wait(fid)
    member.call("GET", f"/v1/files/{fid}/download")
    assert member.call("GET", "/v1/audit").status_code == 403
    events = admin.call("GET", "/v1/audit", params={"file_id": fid}).json()["events"]
    assert {"file.upload_started", "file.download"} <= {e["action"] for e in events}


INTERNAL = os.environ.get("E2E_INTERNAL_API_URL", "http://localhost:8001")


def test_tenant_admin_api_end_to_end():
    tenant = "adm" + uuid.uuid4().hex[:8]
    member = Client(tenant=tenant, email=f"m-{tenant}@a.test")
    admin = Client(tenant=tenant, roles=["tenant_admin"])
    fid = member.upload("a.txt", f"admin api {token()}".encode())
    member.wait(fid)
    assert member.call("GET", "/v1/admin/users").status_code == 403
    users = admin.call("GET", "/v1/admin/users").json()["users"]
    assert {u["user_id"] for u in users} == {member.user, admin.user}
    assert admin.call("POST", f"/v1/admin/users/{member.user}/deactivate").status_code == 200
    time.sleep(31)  # identity cache TTL in other API processes
    assert member.call("GET", "/v1/me").status_code == 403
    overview = admin.call("GET", "/v1/admin/overview").json()
    assert overview["stats"]["files"] == 1
    assert admin.call("GET", "/v1/admin/usage", params={"days": 7}).json()["days"] == 7


def test_a_suspension_through_the_internal_api_applies_at_once_on_the_public_one():
    # two processes, one cache each: the change is broadcast over Redis, so the public API doesn't serve the
    # suspended tenant from its cache for IDENTITY_CACHE_TTL_S (30 s); checked within a few seconds
    member = Client(tenant=f"bc-{uuid.uuid4().hex[:8]}")
    assert member.call("GET", "/v1/me").status_code == 200          # resolved and cached on the public api
    ops = Client(tenant="platform", roles=["platform_admin"])
    r = requests.post(INTERNAL + f"/v1/platform/tenants/{member.tenant}/suspend", headers=ops.h, timeout=10)
    assert r.status_code == 200, r.text
    deadline = time.time() + 5
    while member.call("GET", "/v1/me").status_code != 403:
        assert time.time() < deadline, "the public API still serves the suspended tenant from its cache"
        time.sleep(0.2)


def test_platform_api_only_on_internal_instance():
    ops = Client(tenant="platform", roles=["platform_admin"])
    assert ops.call("GET", "/v1/platform/tenants").status_code == 404  # public instance
    r = requests.get(INTERNAL + "/v1/platform/tenants", headers=ops.h, timeout=10)
    assert r.status_code == 200 and "tenants" in r.json()
    member = Client()
    member.call("GET", "/v1/me")
    r = requests.patch(INTERNAL + f"/v1/platform/tenants/{member.tenant}", headers=ops.h,
                       json={"plan": "pro", "keep_versions": 5}, timeout=10)
    assert r.status_code == 200 and r.json()["tenant"]["plan"] == "pro"
    assert requests.get(INTERNAL + "/v1/platform/tenants", headers=member.h, timeout=10).status_code == 403


# ------------------------------------------------------- end-user app endpoints
def test_file_listing_batch_status_and_cancel_end_to_end():
    c = Client()
    ready = c.upload("listed.txt", f"listing {token()}".encode())
    c.wait(ready)
    pending = c.init("pending.txt", f"never sent {token()}".encode())["file_id"]

    r = c.call("GET", "/v1/files", params={"scope": "mine", "status": "ready"})
    assert r.status_code == 200, r.text
    assert [f["file_id"] for f in r.json()["files"]] == [ready]
    names = [f["filename"] for f in c.call("GET", "/v1/files", params={"sort": "name"}).json()["files"]]
    assert names == ["listed.txt", "pending.txt"]
    assert [f["file_id"] for f in c.call("GET", "/v1/files", params={"q": "pend"}).json()["files"]] == [pending]

    unknown = "0" * 32
    batch = c.call("GET", "/v1/uploads", params={"ids": f"{ready},{pending},{unknown}"}).json()
    assert {f["file_id"]: f["status"] for f in batch["files"]} == {ready: "indexed", pending: "pending"}
    assert batch["missing"] == [unknown]
    assert c.call("GET", "/v1/uploads", params={"ids": "not-an-id"}).status_code == 400

    assert c.call("POST", f"/v1/uploads/{pending}/cancel").json()["status"] == "canceled"
    assert c.call("GET", f"/v1/uploads/{pending}").status_code == 404
    r = c.call("POST", f"/v1/uploads/{ready}/cancel")
    assert r.status_code == 409 and r.json()["error"] == "not_pending"


def test_rejections_carry_reason_codes():
    c = Client()
    fid = c.upload("fake.pdf", b"plain text pretending to be a pdf")
    assert c.wait(fid)["reason_code"] == "type_mismatch"
    fid = c.upload("eicar.txt", EICAR)
    assert c.wait(fid)["reason_code"] == "malware"


def test_storage_cors_allows_the_web_app():
    # The browser uploads straight to storage from http://localhost:3001.
    storage = os.environ.get("E2E_STORAGE_URL", "http://localhost:8333")
    r = requests.options(f"{storage}/uploads-untrusted/x", timeout=10, headers={
        "Origin": "http://localhost:3001", "Access-Control-Request-Method": "PUT"})
    assert r.headers.get("Access-Control-Allow-Origin") in ("http://localhost:3001", "*"), r.headers


# ------------------------------------------------------- ops surface
def test_readyz_checks_every_dependency_of_the_stack():
    r = requests.get(API + "/readyz", timeout=10)
    assert r.status_code == 200, r.text
    body = r.json()
    every = {"postgres", "elasticsearch", "kafka", "storage", "redis", "embedder"}
    # postgres_read only where DATABASE_READ_URL is set (the kind lab's replica reads; not compose)
    assert set(body["checks"]) - {"postgres_read"} == every
    # the whole stack is up (embedder: the service answers and the index holds its model's vectors)
    assert all(c["ok"] for c in body["checks"].values()), body
    assert body["status"] == "ok"


def test_metrics_are_not_on_the_public_port():
    assert requests.get(API + "/metrics", timeout=5).status_code == 404


def test_bad_tokens_from_one_address_get_cut_off():
    # A made-up client address (compose trusts X-Forwarded-For from the docker
    # networks), so this doesn't use up the auth-failure budget of the address
    # every other test comes from.
    attacker = f"198.51.100.{random.randint(1, 254)}"
    bad = {"Authorization": "Bearer " + "x" * 40, "X-Forwarded-For": attacker}
    codes = [requests.get(API + "/v1/files", headers=bad, timeout=5).status_code for _ in range(30)]
    assert codes[0] == 401 and 429 in codes, codes
    # a valid token from the same address is refused too until the budget refills
    good = {"Authorization": Client().h["Authorization"], "X-Forwarded-For": attacker}
    assert requests.get(API + "/v1/files", headers=good, timeout=5).status_code == 429
    # other addresses are unaffected
    assert Client().call("GET", "/v1/files").status_code == 200
