import pytest

pytest.importorskip("fastapi")

from helpers import AsgiClient, drain, init_body  # noqa: E402

from giodat.api import create_app  # noqa: E402

DATA = b"distributed search with kafka and elasticsearch " * 3
ALICE = {"X-User-Id": "alice", "X-Tenant-Id": "acme"}


@pytest.fixture
def api(c):
    return AsgiClient(create_app(c), headers=ALICE)


def test_health(api):
    assert api.get("/healthz").json() == {"ok": True}


def test_liveness_answers_while_every_api_thread_is_busy(c):
    # an overloaded API (every worker thread on a slow search) must still answer /healthz: queued behind the work, the
    # kubelet's liveness check timed out and restarted a pod that was only busy (the load probe on kind, 2026-11-18),
    # which makes an overload worse. /readyz may wait: going unready under load is how a pod sheds traffic
    import asyncio
    import threading

    import anyio
    import anyio.to_thread
    app = create_app(c)
    release = threading.Event()

    sent: dict[str, int] = {}

    async def scenario() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1   # API_THREADS=1, all of it taken below
        async with anyio.create_task_group() as tg:
            tg.start_soon(anyio.to_thread.run_sync, release.wait)
            await anyio.sleep(0.05)

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                if message["type"] == "http.response.start":
                    sent["status"] = message["status"]
            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                     "scheme": "http", "path": "/healthz", "raw_path": b"/healthz", "root_path": "",
                     "query_string": b"", "server": ("test", 80), "client": ("127.0.0.1", 1), "headers": []}
            try:
                with anyio.fail_after(2):
                    await app(scope, receive, send)
            finally:
                release.set()

    asyncio.run(scenario())
    assert sent["status"] == 200


@pytest.mark.parametrize("headers", [{"X-User-Id": "", "X-Tenant-Id": ""},
                                     {"X-User-Id": "a b", "X-Tenant-Id": "acme"},
                                     {"X-User-Id": "alice", "X-Tenant-Id": "x" * 65}])
def test_auth_required(c, headers):
    r = AsgiClient(create_app(c), headers=headers).post("/v1/uploads", json_body={})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"


def test_full_flow_over_http(c, api):
    r = api.post("/v1/uploads", json_body=init_body("notes.txt", DATA), headers={"Idempotency-Key": "k1"})
    assert r.status_code == 201
    body = r.json()
    c.store.upload_post(body["upload"], DATA)

    r = api.post(f"/v1/uploads/{body['file_id']}/complete")
    assert r.status_code == 202 and r.json()["verification"] == "queued"

    drain(c)
    assert api.get(f"/v1/uploads/{body['file_id']}").json()["status"] == "indexed"

    res = api.get("/v1/search", params={"q": "kafka elasticsearch"}).json()["results"]
    assert res[0]["file_id"] == body["file_id"] and res[0]["filename"] == "notes.txt"

    assert api.get(f"/v1/files/{body['file_id']}/download").json()["url"].startswith("memory-download://")

    assert api.delete(f"/v1/files/{body['file_id']}").status_code == 202
    drain(c)
    assert api.get("/v1/search", params={"q": "kafka"}).json()["results"] == []


def test_dedupe_returns_200(c, api):
    api.post("/v1/uploads", json_body=init_body("a.txt", DATA))
    assert api.post("/v1/uploads", json_body=init_body("a.txt", DATA)).status_code in (200, 201)


def test_error_mapping(api):
    assert api.post("/v1/uploads", json_body={"filename": "a.exe"}).status_code == 400
    r = api.get("/v1/uploads/" + "0" * 32)
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    assert api.get("/v1/search", params={"q": ""}).status_code == 400
    assert api.get("/v1/search", params={"q": "x", "k": "abc"}).status_code == 400
    r = api.get("/v1/search", params={"q": "x", "cursor": "e30"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    assert api.get("/v1/search", params={"q": "x"}).json()["next_cursor"] is None


def test_validation_errors_use_our_error_shape(api):
    r = api.post("/v1/uploads", json_body={"filename": "a.txt", "size": -1, "mime": "text/plain",
                                           "sha256": "a" * 64})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request" and "size" in r.json()["message"]
    assert api.get("/v1/uploads/not-a-hex-id").status_code == 400
    assert api.get("/v1/search", params={"q": "x", "k": "51"}).status_code == 400
    assert api.get("/v1/search", params={"q": "x", "mode": "fuzzy"}).status_code == 400


def test_auth_checked_before_body_validation(c):
    r = AsgiClient(create_app(c)).post("/v1/uploads", json_body={})
    assert r.status_code == 401


def app_with(container, settings, **changes):
    from dataclasses import replace

    c = container(replace(settings, **changes))
    return c, AsgiClient(create_app(c), headers=ALICE)


def test_docs_are_off_by_default(api):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert api.get(path).status_code == 404


def test_openapi_schema_when_docs_enabled(container, settings):
    _, api = app_with(container, settings, api_docs_enabled=True)
    paths = api.get("/openapi.json").json()["paths"]
    assert {"/v1/uploads", "/v1/uploads/{file_id}/complete", "/v1/search", "/readyz"} <= set(paths)
    assert api.get("/docs").status_code == 200


def test_invalid_json(api):
    r = api.request("POST", "/v1/uploads", headers={"content-type": "application/json"})
    # empty body is treated as {} -> missing fields
    assert r.status_code == 400


def test_other_tenant_cannot_see_file(c, api):
    body = api.post("/v1/uploads", json_body=init_body("a.txt", DATA)).json()
    intruder = AsgiClient(create_app(c), headers={"X-User-Id": "mallory", "X-Tenant-Id": "evilcorp"})
    assert intruder.get(f"/v1/uploads/{body['file_id']}").status_code == 404
    # the same user id claiming another tenant is refused before any lookup
    impostor = AsgiClient(create_app(c), headers={"X-User-Id": "alice", "X-Tenant-Id": "evilcorp"})
    r = impostor.get(f"/v1/uploads/{body['file_id']}")
    assert r.status_code == 403 and r.json()["error"] == "wrong_tenant"


def test_unhandled_errors_are_500_without_details(c, api):
    def boom(*a, **k):
        raise RuntimeError("db password is hunter2")
    c.uploads.status = boom
    r = api.get("/v1/uploads/" + "0" * 32)
    assert r.status_code == 500 and "hunter2" not in r.body.decode()


def test_dependency_timeouts_become_503(c, api):
    class PoolTimeout(Exception):
        pass

    def slow(*a, **k):
        raise PoolTimeout("couldn't get a connection after 5.00 sec")
    c.uploads.status = slow
    r = api.get("/v1/uploads/" + "0" * 32)
    assert r.status_code == 503 and r.headers.get("retry-after") == "2"


def test_is_overload_checks_cause_chain():
    from giodat.api import is_overload

    class ReadTimeout(Exception):
        pass
    try:
        try:
            raise ReadTimeout()
        except ReadTimeout as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as exc:
        assert is_overload(exc)
    assert not is_overload(ValueError("nope"))


# ------------------------------------------------------------------ rate limiting
def tight_app(container, settings, **limits):
    from dataclasses import replace

    from giodat.config import RateLimits
    c = container(replace(settings, rate_limits=RateLimits(**limits)))
    return c, AsgiClient(create_app(c), headers=ALICE)


def test_search_rate_limited_with_headers(container, settings):
    from giodat.config import RateLimit
    _, client = tight_app(container, settings, search_user=RateLimit(per_minute=60, burst=2))
    ok = client.get("/v1/search", params={"q": "x"})
    assert ok.status_code == 200
    assert ok.headers["x-ratelimit-limit"] == "2" and ok.headers["x-ratelimit-remaining"] == "1"
    client.get("/v1/search", params={"q": "x"})
    limited = client.get("/v1/search", params={"q": "x"})
    assert limited.status_code == 429 and limited.json()["error"] == "rate_limited"
    assert int(limited.headers["retry-after"]) >= 1


def test_tenant_bucket_shared_across_users(container, settings):
    from giodat.config import RateLimit
    c, alice = tight_app(container, settings, upload_tenant=RateLimit(per_minute=60, burst=1))
    bob = AsgiClient(create_app(c), headers={"X-User-Id": "bob", "X-Tenant-Id": "acme"})
    assert alice.post("/v1/uploads", json_body=init_body("a.txt", DATA)).status_code == 201
    assert bob.post("/v1/uploads", json_body=init_body("b.txt", DATA + b"!")).status_code == 429


def test_rate_limits_are_per_route_group(container, settings):
    from giodat.config import RateLimit
    _, client = tight_app(container, settings, search_user=RateLimit(per_minute=60, burst=1))
    client.get("/v1/search", params={"q": "x"})
    assert client.get("/v1/search", params={"q": "x"}).status_code == 429
    assert client.get("/v1/uploads/" + "0" * 32).status_code == 404  # read group unaffected


# ------------------------------------------------------------------ JWT mode
def test_jwt_mode_over_http(container, settings):
    import time
    from dataclasses import replace

    import jwt as pyjwt

    secret = "x" * 40
    c = container(replace(settings, auth_mode="jwt", jwt_secret=secret, jwt_algorithms="HS256"))
    app = create_app(c)
    tok = pyjwt.encode({"sub": "alice", "tenant_id": "acme", "exp": int(time.time()) + 60}, secret, "HS256")

    ok = AsgiClient(app, headers={"Authorization": f"Bearer {tok}"}).post(
        "/v1/uploads", json_body=init_body("a.txt", DATA))
    assert ok.status_code == 201 and c.repo.get(ok.json()["file_id"]).owner_id == "alice"

    spoof = AsgiClient(app, headers=ALICE).post("/v1/uploads", json_body=init_body("a.txt", DATA))
    assert spoof.status_code == 401  # identity headers are ignored in jwt mode
    assert spoof.headers["www-authenticate"].startswith("Bearer")



# ------------------------------------------------------------------ identity & sharing over HTTP
def test_me_and_suspension(c, api):
    me = api.get("/v1/me").json()
    assert me["user"]["user_id"] == "alice" and me["tenant"]["tenant_id"] == "acme"
    assert me["tenant"]["used_bytes"] == 0
    api.post("/v1/uploads", json_body=init_body("a.txt", DATA))  # reserves its size against the quota
    assert api.get("/v1/me").json()["tenant"]["used_bytes"] == len(DATA)
    from giodat.domain import TenantStatus
    c.admin.set_tenant_status("acme", TenantStatus.SUSPENDED)
    r = api.get("/v1/me")
    assert r.status_code == 403 and r.json()["error"] == "tenant_suspended"


def test_share_endpoints(c, api):
    bob = AsgiClient(create_app(c), headers={"X-User-Id": "bob", "X-Tenant-Id": "acme"})
    bob.get("/v1/me")  # provisions bob
    c.repo.update_account("bob", email="bob@acme.com")
    body = api.post("/v1/uploads", json_body=init_body("a.txt", DATA)).json()
    c.store.upload_post(body["upload"], DATA)
    api.post(f"/v1/uploads/{body['file_id']}/complete")
    drain(c)

    r = api.post(f"/v1/files/{body['file_id']}/shares", json_body={"email": "bob@acme.com"})
    assert r.status_code == 201
    assert api.post(f"/v1/files/{body['file_id']}/shares", json_body={"email": "bob@acme.com"}).status_code == 200
    drain(c)
    assert bob.get("/v1/search", params={"q": "kafka"}).json()["results"][0]["file_id"] == body["file_id"]
    assert bob.get(f"/v1/files/{body['file_id']}/shares").status_code == 403  # sees it, not owner
    assert api.delete(f"/v1/files/{body['file_id']}/shares/bob").status_code == 200


# ------------------------------------------------------------------ observability over HTTP
def test_request_id_echoed_and_metrics_off_the_public_port(container, api, settings):
    r = api.get("/v1/uploads/" + "0" * 32, headers={"X-Request-Id": "client-req-12345"})
    assert r.headers["x-request-id"] == "client-req-12345"
    generated = api.get("/healthz").headers["x-request-id"]
    assert len(generated) == 32
    assert api.get("/metrics").status_code == 404  # served on METRICS_PORT instead

    _, internal = app_with(container, settings, metrics_on_api_port=True)  # opt-in for setups without a second port
    internal.get("/v1/uploads/" + "0" * 32)
    text = internal.get("/metrics").body.decode()
    assert 'route="/v1/uploads/{file_id}"' in text  # template, not the raw id
    assert "0" * 32 not in text


# ------------------------------------------------------------------ versions, ask, facets, audit over HTTP
def _upload_http(c, client, name, data):
    body = client.post("/v1/uploads", json_body=init_body(name, data)).json()
    c.store.upload_post(body["upload"], data)
    client.post(f"/v1/uploads/{body['file_id']}/complete")
    drain(c)
    return body["file_id"]


def test_versions_over_http(c, api):
    fid = _upload_http(c, api, "a.txt", DATA)
    r = api.post(f"/v1/files/{fid}/versions", json_body=init_body("a.txt", b"second version text"),
                 headers={"If-Match": "1"})
    assert r.status_code == 201 and r.json()["version"] == 2
    c.store.upload_post(r.json()["upload"], b"second version text")
    api.post(f"/v1/uploads/{fid}/complete")
    drain(c)
    stale = api.post(f"/v1/files/{fid}/versions", json_body=init_body("a.txt", b"third"), headers={"If-Match": "1"})
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    assert api.post(f"/v1/files/{fid}/versions", json_body=init_body("a.txt", b"x"),
                    headers={"If-Match": "abc"}).status_code == 400
    hist = api.get(f"/v1/files/{fid}/versions").json()
    assert hist["current_version"] == 2 and len(hist["versions"]) == 2
    assert api.get(f"/v1/files/{fid}/download", params={"version": 1}).json()["version"] == 1
    assert api.post(f"/v1/files/{fid}/versions/1/restore").status_code == 201
    drain(c)  # v3 (restored v1) becomes current
    assert api.delete(f"/v1/files/{fid}/versions/3").status_code == 409  # current: refused
    assert api.delete(f"/v1/files/{fid}/versions/2").status_code == 200
    assert api.get(f"/v1/files/{fid}/activity").json()["events"]


def test_search_filters_and_facets_over_http(c, api):
    _upload_http(c, api, "a.txt", DATA)
    r = api.get("/v1/search", params={"q": "kafka", "types": "text", "facets": "true"}).json()
    assert r["results"] and r["filters"]["types"] == ["text"] and r["facets"]["type"][0]["value"] == "text"
    assert api.get("/v1/search", params={"q": "kafka", "types": "exe"}).status_code == 400
    assert api.get("/v1/search", params={"q": "kafka", "scope": "nope"}).status_code == 400


def test_a_busy_answer_service_answers_503_and_says_when_to_retry(c, api):
    # like the dependency-timeout 503: a client told "busy" learns when to come back (make load-probe checks it)
    from giodat.ports import LLMUnavailable

    def busy(*a, **k):
        raise LLMUnavailable("the answer service is busy, try again")
    c.ask.ask = busy
    r = api.post("/v1/ask", json_body={"question": "When does the tender close?"})
    assert r.status_code == 503 and r.json()["error"] == "llm_unavailable"
    assert int(r.headers.get("retry-after", "0")) > 0


def test_ask_over_http(c, api):
    _upload_http(c, api, "a.txt", DATA)
    r = api.post("/v1/ask", json_body={"question": "What about kafka and elasticsearch?"})
    assert r.status_code == 200 and r.json()["citations"]
    assert api.post("/v1/ask", json_body={"question": ""}).status_code == 400


def test_audit_endpoint_requires_admin_role(c):
    app = create_app(c)
    member = AsgiClient(app, headers=ALICE)
    admin = AsgiClient(app, headers={**ALICE, "X-User-Roles": "tenant_admin"})
    member.get("/v1/me")
    assert member.get("/v1/audit").status_code == 403
    r = admin.get("/v1/audit", params={"limit": 5})
    assert r.status_code == 200 and "events" in r.json()
    assert admin.get("/v1/me").json()["user"]["is_admin"] is True


def test_a_tenant_admin_finds_an_operators_actions_by_their_actor_id(c):
    # operators' actions are recorded in the tenant as `platform:<id>` (README "Audit log"); the filter took only
    # [A-Za-z0-9_-] and refused the colon (400), so they couldn't be found
    from giodat.domain import TenantStatus, User
    app = create_app(c)
    admin = AsgiClient(app, headers={**ALICE, "X-User-Roles": "tenant_admin"})
    admin.get("/v1/me")
    c.admin.set_tenant_status("acme", TenantStatus.ACTIVE, actor=User("ops", "platform"))
    r = admin.get("/v1/audit", params={"actor": "platform:ops"})
    assert r.status_code == 200
    assert [e["action"] for e in r.json()["events"]] == ["admin.tenant_active"]
    for bad in ("platform:", "platform:ops:x", "other:ops", "a" * 65):
        assert admin.get("/v1/audit", params={"actor": bad}).status_code in (400, 422), bad


# ------------------------------------------------------------------ admin + platform routes
def test_admin_routes_need_tenant_admin(c):
    app = create_app(c)
    member = AsgiClient(app, headers=ALICE)
    admin = AsgiClient(app, headers={"X-User-Id": "root", "X-Tenant-Id": "acme", "X-User-Roles": "tenant_admin"})
    member.get("/v1/me")
    assert member.get("/v1/admin/users").status_code == 403
    users = admin.get("/v1/admin/users").json()["users"]
    assert {u["user_id"] for u in users} == {"alice", "root"}
    assert admin.post("/v1/admin/users/alice/deactivate").json()["status"] == "deactivated"
    assert member.get("/v1/me").status_code == 403  # admin action invalidates the identity cache
    assert admin.post("/v1/admin/users/alice/purge", json_body={"confirm": "nope"}).status_code == 400
    r = admin.post("/v1/admin/users/alice/purge", json_body={"confirm": "alice"})
    assert r.status_code == 202 and r.json() == {"user_id": "alice", "status": "purging"}   # a job does the rest
    assert admin.get("/v1/admin/usage", params={"days": 7}).json()["days"] == 7
    assert admin.get("/v1/admin/overview").json()["tenant"]["tenant_id"] == "acme"


def test_platform_routes_absent_unless_enabled(container, c, settings):
    from dataclasses import replace

    ops = {"X-User-Id": "ops", "X-Tenant-Id": "platform", "X-User-Roles": "platform_admin"}
    public = AsgiClient(create_app(c), headers=ops)
    assert public.get("/v1/platform/tenants").status_code == 404
    # the tenant console (public API) mustn't offer platform pages, whatever the token says
    assert public.get("/v1/me").json()["user"]["is_platform_admin"] is False
    internal = container(replace(settings, platform_api_enabled=True))
    client = AsgiClient(create_app(internal), headers=ops)
    assert client.get("/v1/platform/tenants").status_code == 200
    assert client.get("/v1/me").json()["user"]["is_platform_admin"] is True
    AsgiClient(create_app(internal), headers=ALICE).get("/v1/me")
    r = client.request("PATCH", "/v1/platform/tenants/acme", json_body={"plan": "pro"})
    assert r.status_code == 200 and r.json()["tenant"]["plan"] == "pro"
    assert client.request("PATCH", "/v1/platform/tenants/acme", json_body={"used_bytes": 1}).status_code == 400
    member = AsgiClient(create_app(internal), headers=ALICE)
    assert member.get("/v1/platform/tenants").status_code == 403


# ------------------------------------------------------------------ listing / batch / cancel over HTTP
def test_list_batch_cancel_over_http(c, api):
    fid = _upload_http(c, api, "a.txt", DATA)
    pending = api.post("/v1/uploads", json_body=init_body("b.txt", b"pending")).json()["file_id"]
    listing = api.get("/v1/files", params={"scope": "mine", "sort": "name"}).json()
    assert [f["filename"] for f in listing["files"]] == ["a.txt", "b.txt"]
    assert api.get("/v1/files", params={"scope": "nope"}).status_code == 400
    batch = api.get("/v1/uploads", params={"ids": f"{fid},{pending}"}).json()
    assert {f["file_id"] for f in batch["files"]} == {fid, pending}
    assert api.get("/v1/uploads", params={"ids": "not-an-id"}).status_code == 400
    assert api.post(f"/v1/uploads/{pending}/cancel").json()["status"] == "canceled"
    assert api.post(f"/v1/uploads/{fid}/cancel").status_code == 409


# ------------------------------------------------------------------ readiness, per-IP guard over HTTP
def test_readyz_reports_dependencies_and_fails_only_on_required_ones(container, settings):
    c, api = app_with(container, settings, ready_cache_s=0)
    r = api.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert set(r.json()["checks"]) == {"postgres", "elasticsearch", "kafka", "storage"}

    c.index.down = True  # search is broken, uploads still work: stay in rotation
    r = api.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["checks"]["elasticsearch"]["ok"] is False

    c.repo.pool = _PoolDown()  # nothing works without Postgres
    r = api.get("/readyz")
    assert r.status_code == 503 and r.json()["ready"] is False
    assert "error" not in str(r.json())  # no internals leaked
    assert r.headers["cache-control"] == "no-store"


class _PoolDown:
    """A connection pool whose database doesn't answer (this test's repository only: the pool itself is shared)."""
    def connection(self, *args, **kwargs):
        raise ConnectionError("postgres down")


def test_a_read_replica_down_degrades_readyz_and_never_makes_it_fail(container, settings):
    c, api = app_with(container, settings, ready_cache_s=0, database_read_url="postgresql://replica.invalid/search")
    r = api.get("/readyz")
    check = r.json()["checks"]["postgres_read"]
    assert check["ok"] is True and check["required"] is False
    c.repo.read_pool = _PoolDown()  # the audit log, usage and stats can't be read: everything else still works
    r = api.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["checks"]["postgres_read"]["ok"] is False


def test_bad_token_flood_is_cut_off_before_verification(container, settings, monkeypatch):
    from giodat.config import RateLimit, RateLimits
    c, _ = app_with(container, settings, auth_mode="jwt", jwt_secret="s" * 32, jwt_algorithms="HS256",
                    rate_limits=RateLimits(ip_auth_fail=RateLimit(per_minute=1, burst=3)))
    verified = []
    real = c.authenticator.authenticate
    monkeypatch.setattr(c.authenticator, "authenticate", lambda h: verified.append(1) or real(h))
    bad = AsgiClient(create_app(c), headers={"Authorization": "Bearer not-a-real-token"})
    statuses = [bad.get("/v1/files").status_code for _ in range(6)]
    assert statuses == [401, 401, 401, 429, 429, 429]
    assert len(verified) == 3  # the rest never reached token verification
    assert bad.get("/healthz").status_code == 200  # probes are never limited


def test_http_status_lives_in_the_api_layer():
    from giodat import domain
    from giodat.api import HTTP_STATUS, http_status
    from giodat.auth import Unauthorized
    from giodat.ports import Decision, LLMUnavailable
    from giodat.ratelimit import RateLimited

    # every business error type has its own status (a new one must be added to HTTP_STATUS)
    assert set(domain.DomainError.__subclasses__()) <= set(HTTP_STATUS)
    assert not hasattr(domain.DomainError, "http_status")
    cases = {domain.ValidationError("x"): 400, domain.Forbidden("x"): 403, domain.NotFound("x"): 404,
             domain.Conflict("x"): 409, domain.QuotaExceeded("x"): 413, domain.DomainError("x"): 400,
             Unauthorized("x"): 401, RateLimited(Decision(False, 1, 0, 1.0)): 429, LLMUnavailable("x"): 503}
    assert {type(e).__name__: http_status(e) for e in cases} == {type(e).__name__: s for e, s in cases.items()}
    # infrastructure errors aren't business rules
    assert not any(issubclass(t, domain.DomainError) for t in (Unauthorized, RateLimited, LLMUnavailable))


def _post_streamed(app, total: int, chunk: int, content_length: bool) -> tuple[int, int]:
    """POST `total` bytes in `chunk`-sized pieces without credentials; (status, bytes the app read)."""
    import asyncio
    read = 0

    async def receive():
        nonlocal read
        n = min(chunk, total - read)
        read += n
        return {"type": "http.request", "body": b"x" * n, "more_body": read < total}

    status = {}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]

    headers = [(b"content-type", b"application/json")]
    if content_length:
        headers.append((b"content-length", str(total).encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/v1/uploads", "raw_path": b"/v1/uploads", "root_path": "",
             "query_string": b"", "server": ("test", 80), "client": ("203.0.113.9", 1), "headers": headers}
    asyncio.run(app(scope, receive, send))
    return status.get("code", 0), read


@pytest.mark.parametrize("content_length", [True, False], ids=["declared", "chunked"])
def test_an_oversized_body_is_refused_before_the_api_reads_it(c, content_length):
    # FastAPI reads a JSON body before any dependency (the token check) runs: without a limit anyone
    # could make the API buffer gigabytes. Declared or streamed, it stops at the limit.
    from giodat.api import MAX_BODY_BYTES

    status, read = _post_streamed(create_app(c), total=64 * MAX_BODY_BYTES, chunk=64 * 1024,
                                  content_length=content_length)
    assert status == 413
    assert read <= MAX_BODY_BYTES + 64 * 1024  # stopped within one chunk of the limit


def test_billing_over_http_for_tenant_admins_and_operators(container, c, settings):
    from dataclasses import replace

    internal = container(replace(settings, platform_api_enabled=True))
    admin = {"X-User-Id": "alice", "X-Tenant-Id": "acme", "X-User-Roles": "tenant_admin"}
    ops = AsgiClient(create_app(internal), headers={"X-User-Id": "ops", "X-Tenant-Id": "platform",
                                                    "X-User-Roles": "platform_admin"})
    tenant_admin = AsgiClient(create_app(internal), headers=admin)
    member = AsgiClient(create_app(internal), headers={"X-User-Id": "bob", "X-Tenant-Id": "acme"})
    assert tenant_admin.get("/v1/admin/billing").status_code == 200
    assert member.get("/v1/admin/billing").status_code == 403
    assert tenant_admin.get("/v1/admin/billing", params={"period": "2026-13"}).status_code == 400
    period = internal.usage.today().strftime("%Y-%m")
    internal.billing.close(period)
    r = ops.request("PATCH", "/v1/platform/tenants/acme", json_body={"billing_customer_id": "cus_1"})
    assert r.status_code == 200 and r.json()["tenant"]["billing_customer_id"] == "cus_1"
    adj = {"period": period, "meter": "seats", "amount": "-1", "reason": "duplicate account"}
    r = ops.post("/v1/platform/tenants/acme/billing/adjustments", json_body=adj)
    assert r.status_code == 201 and r.json()["amount"] == "-1.000"
    assert tenant_admin.post("/v1/platform/tenants/acme/billing/adjustments", json_body=adj).status_code == 403
    view = ops.get("/v1/platform/tenants/acme/billing", params={"period": period}).json()
    assert view["billing_customer_id"] == "cus_1" and len(view["period"]["adjustments"]) == 1
    rows = ops.get("/v1/platform/billing", params={"period": period}).json()["tenants"]
    assert any(t["tenant_id"] == "acme" and t["linked"] for t in rows)
    export = ops.get("/v1/platform/billing/export", params={"period": period}).json()
    assert export["csv"].startswith("tenant_id,billing_customer_id,") and "duplicate account" in export["csv"]
    assert tenant_admin.get("/v1/platform/billing/export", params={"period": period}).status_code == 403
