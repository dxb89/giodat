"""HTTP API (FastAPI). OpenAPI docs at /docs when API_DOCS_ENABLED (dev).

Auth: `Authorization: Bearer <JWT>` (AUTH_MODE=jwt). AUTH_MODE=dev-headers
trusts X-User-Id / X-Tenant-Id and is for local development only.
Rate limits: per user and per tenant token buckets in Redis, per route group.

Endpoints are plain `def` functions: FastAPI runs them in a threadpool, which
is what we want because the services do blocking I/O (boto3, psycopg).
"""
from __future__ import annotations

import logging
import math
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Awaitable, Callable, Literal, Optional

import anyio
import anyio.to_thread
from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import metrics
from .auth import Unauthorized
from .bootstrap import Container
from .domain import (
    AccountStatus,
    Conflict,
    DomainError,
    Forbidden,
    NotFound,
    QuotaExceeded,
    TenantStatus,
    User,
    ValidationError,
)
from .identity import Identity
from .obs import log_fields, span, trace
from .ports import Decision, LLMUnavailable
from .ratelimit import RateLimited, enforce
from .search import SearchFilters

log = logging.getLogger(__name__)
CallNext = Callable[[Request], Awaitable[Response]]  # the next handler, in http middleware
FileId = Path(..., pattern=r"^[0-9a-f]{32}$", description="server-generated file id")

# The API takes JSON only (file bytes go to storage directly); the largest real body is a few KB.
MAX_BODY_BYTES = 1 << 20


class _BodyTooLarge(Exception):
    pass


class BodyLimit:
    """Refuse request bodies over MAX_BODY_BYTES (413) before they're buffered. FastAPI reads a JSON body
    before any dependency runs, the token check included, so without this anyone could make the API hold
    gigabytes. A declared Content-Length is refused at once; a streamed body stops at the limit."""

    def __init__(self, app: Callable[..., Awaitable[None]]):
        self.app = app

    async def __call__(self, scope: dict, receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]]) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            return await self._refuse(send)
        received, exceeded = 0, False

        async def limited_receive() -> dict:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    exceeded = True
                    raise _BodyTooLarge  # FastAPI turns it into a 400: replaced by the 413 below
            return message

        async def guarded_send(message: dict) -> None:
            if not exceeded:
                await send(message)
            elif message["type"] == "http.response.start":
                await self._refuse(send)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLarge:  # read outside FastAPI's body parsing (e.g. by a middleware)
            await self._refuse(send)

    @staticmethod
    async def _refuse(send: Callable[[dict], Awaitable[None]]) -> None:
        body = b'{"error":"request_too_large","message":"request body over 1 MiB"}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


# ------------------------------------------------------------------ schemas
class InitUploadBody(BaseModel):
    filename: str = Field(..., max_length=1024, examples=["q3-report.pdf"])
    size: int = Field(..., gt=0, description="bytes")
    mime: str = Field(..., max_length=255, examples=["application/pdf"])
    sha256: str = Field(..., min_length=64, max_length=64, description="hex digest of the file")
    comment: Optional[str] = Field(default=None, max_length=500, description="version note")


class ErrorBody(BaseModel):
    error: str
    message: str


BUSY_RETRY_AFTER = "2"  # Retry-After (seconds) on a 503: overloaded, or the answer service busy

ERRORS: dict[int | str, dict[str, Any]] = {s: {"model": ErrorBody} for s in (400, 401, 403, 404, 409, 413, 429)}

def headers_for(decision: Optional[Decision]) -> dict[str, str]:
    """X-RateLimit-* and Retry-After for a rate-limit decision."""
    if decision is None or decision.remaining < 0:  # fail-open: no meaningful numbers
        return {}
    h = {"X-RateLimit-Limit": str(decision.limit), "X-RateLimit-Remaining": str(max(0, decision.remaining))}
    if not decision.allowed:
        h["Retry-After"] = str(max(1, math.ceil(decision.retry_after_s)))
    return h


# HTTP status per error type. Services raise typed errors; only this layer knows HTTP.
# isinstance order: put a subclass before its parent. Any other DomainError is a 400.
HTTP_STATUS: dict[type[Exception], int] = {
    ValidationError: 400, Unauthorized: 401, Forbidden: 403, NotFound: 404, Conflict: 409,
    QuotaExceeded: 413, RateLimited: 429, LLMUnavailable: 503,
}


def http_status(exc: Exception) -> int:
    return next((status for cls, status in HTTP_STATUS.items() if isinstance(exc, cls)), 400)


class ShareBody(BaseModel):
    email: str = Field(..., max_length=254, examples=["bob@acme.com"])
    role: Literal["viewer", "editor"] = "viewer"


class PurgeBody(BaseModel):
    confirm: str = Field(..., description="must repeat the user id")


class TenantPatch(BaseModel):
    model_config = {"extra": "forbid"}
    quota_bytes: Optional[int] = Field(default=None, gt=0)
    plan: Optional[str] = Field(default=None, min_length=1, max_length=64)
    rate_multiplier: Optional[float] = Field(default=None, gt=0, le=100)
    name: Optional[str] = Field(default=None, max_length=200)
    keep_versions: Optional[int] = Field(default=None, ge=0, le=1000)
    # the tenant at the billing provider (ADR 53); "" unlinks: metered, never pushed
    billing_customer_id: Optional[str] = Field(default=None, max_length=200)


class AdjustmentBody(BaseModel):
    model_config = {"extra": "forbid"}
    period: str = Field(..., examples=["2026-11"])
    meter: str = Field(..., examples=["seats", "storage", "ai_output:claude-x"])
    amount: str = Field(..., max_length=40, examples=["-1"], description="signed; up to 3 decimals")
    reason: str = Field(..., min_length=1, max_length=500)


class AskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000, examples=["What did we decide about shard sizing?"])
    types: Optional[str] = Field(default=None, description="comma-separated: pdf,docx,text,markdown")
    owner: Optional[str] = None
    scope: Literal["all", "mine", "shared"] = "all"
    after: Optional[str] = Field(default=None, description="YYYY-MM-DD")
    before: Optional[str] = Field(default=None, description="YYYY-MM-DD")


def is_overload(exc: BaseException) -> bool:
    """Timeouts from any adapter (pool wait, statement timeout, HTTP read timeout)."""
    names = {type(e).__name__ for e in (exc, exc.__cause__, exc.__context__) if e is not None}
    return bool(names & {"PoolTimeout", "QueryCanceled", "ReadTimeout", "ConnectTimeout",
                         "ConnectTimeoutError", "ReadTimeoutError", "TimeoutError", "Timeout"})


# ------------------------------------------------------------------ dependencies
def get_container(request: Request) -> Container:
    return request.app.state.container


def get_identity(request: Request) -> Identity:
    """Verify the token (401), then resolve tenant + user, provisioning them on
    first sight and rejecting suspended tenants / deactivated users (403)."""
    c: Container = request.app.state.container
    user = c.authenticator.authenticate(request.headers)
    identity = c.identity.resolve(user)
    request.state.identity = identity
    return identity


def rate_limit(route: str) -> Callable[..., User]:
    """Dependency factory: route groups are 'upload', 'search' and 'read'.
    Limits are scaled by the tenant's plan (rate_multiplier)."""
    def dependency(request: Request, response: Response,
                   identity: Identity = Depends(get_identity)) -> User:
        c: Container = request.app.state.container
        user = identity.user
        user_limit, tenant_limit = (identity.scale(x) for x in c.settings.rate_limits.for_route(route))
        decision = enforce(c.rate_limiter, route, user.user_id, user.tenant_id, user_limit, tenant_limit)
        response.headers.update(headers_for(decision))
        return user
    return dependency


# ------------------------------------------------------------------ app
def create_app(container: Container) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        # `def` endpoints run on AnyIO's worker threads (default 40 per process).
        # Size this together with DB_POOL_MAX: threads beyond the pool size just
        # queue for a connection (bounded by DB_POOL_TIMEOUT_S).
        anyio.to_thread.current_default_thread_limiter().total_tokens = container.settings.api_threads
        yield

    docs = container.settings.api_docs_enabled  # off in production: no /docs, /redoc, /openapi.json
    app = FastAPI(title="giodat", version="1.0.0", lifespan=lifespan,
                  description="File upload, ingestion pipeline and hybrid search",
                  docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
                  openapi_url="/openapi.json" if docs else None,
                  # FastAPI's own spans would be each request's root, started before `observe` sets its trace id:
                  # the trace would get a random id. Our span (observe) is the request's (ADR 48)
                  telemetry={"tracing": False})
    app.state.container = container

    # Registered first = runs inside `observe` (so rejections still get metrics,
    # logs and a request id) but before routing and token verification.
    app.add_middleware(BodyLimit)
    IP_EXEMPT = {"/healthz", "/readyz", "/metrics"}  # probes and scrapes
    # The guard's own threads: on the default pool it would queue behind slow request handlers
    # (all API_THREADS busy on a slow database) exactly when shedding a flood matters most.
    guard_threads = anyio.CapacityLimiter(16)

    @app.middleware("http")
    async def ip_guard(request: Request, call_next: CallNext) -> Response:
        if request.url.path in IP_EXEMPT:
            return await call_next(request)
        guard = container.ip_guard
        has_credentials = "authorization" in request.headers or "x-user-id" in request.headers
        peer = request.client.host if request.client else None
        # the limiter may talk to Redis: keep blocking I/O off the event loop
        verdict = await anyio.to_thread.run_sync(guard.before, peer, request.headers.get("x-forwarded-for"),
                                                 has_credentials, limiter=guard_threads)
        if verdict.rejected is not None:
            return JSONResponse({"error": "rate_limited", "message": verdict.reason}, status_code=429,
                                headers=headers_for(verdict.rejected))
        response = await call_next(request)
        if response.status_code == 401:
            await anyio.to_thread.run_sync(guard.after, verdict, 401, limiter=guard_threads)
        return response

    @app.middleware("http")
    async def observe(request: Request, call_next: CallNext) -> Response:
        """Trace id per request (X-Request-Id in/out), RED metrics, access log.
        Labels use the route *template* (/v1/uploads/{file_id}) to keep
        metric cardinality bounded."""
        with trace(request.headers.get("x-request-id")) as trace_id, \
                span(f"{request.method}", kind="server", **{"http.request.method": request.method}) as sp:
            start = time.monotonic()
            status = 500
            try:
                response = await call_next(request)
                status = response.status_code
            finally:
                route = request.scope.get("route")
                template = getattr(route, "path", "unmatched")
                sp.rename(f"{request.method} {template}")   # the template, never ids: like the metrics' labels
                sp.set(**{"http.route": template, "http.response.status_code": status})
                elapsed = time.monotonic() - start
                metrics.HTTP_REQUESTS.inc(method=request.method, route=template, status=str(status))
                metrics.HTTP_LATENCY.observe(elapsed, method=request.method, route=template)
                if template not in ("/metrics", "/healthz", "/readyz"):
                    log.info("%s %s %s", request.method, template, status, extra=log_fields(
                        method=request.method, route=template, status=status, ms=round(elapsed * 1000, 1)))
            response.headers["X-Request-Id"] = trace_id
            return response

    if container.settings.metrics_on_api_port:
        # normally off: metrics are served on METRICS_PORT, which isn't exposed publicly
        @app.get("/metrics", include_in_schema=False)
        def metrics_endpoint():
            return PlainTextResponse(metrics.REGISTRY.render(), media_type=metrics.CONTENT_TYPE)

    async def known_error(request: Request, exc: Exception) -> JSONResponse:
        headers = {}
        if isinstance(exc, RateLimited):
            headers = headers_for(exc.decision)
        elif isinstance(exc, Unauthorized):  # 403s (suspended etc.) carry no challenge
            headers = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
        elif isinstance(exc, LLMUnavailable):  # busy or the LLM down: say when to come back, like overload below
            headers = {"Retry-After": BUSY_RETRY_AFTER}
        code = getattr(exc, "code", "error")  # every registered type has one
        return JSONResponse({"error": code, "message": str(exc)}, status_code=http_status(exc),
                            headers=headers)

    # business errors, plus the auth / rate-limit / LLM errors that share their response shape
    for error_type in (DomainError, Unauthorized, RateLimited, LLMUnavailable):
        app.add_exception_handler(error_type, known_error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # keep one error shape across the API (FastAPI's default is a 422 list)
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
        return JSONResponse({"error": "invalid_request",
                             "message": f"{where}: {first.get('msg', 'invalid request')}"},
                            status_code=400)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        if is_overload(exc):
            # a dependency is slow/saturated: tell clients to back off and retry
            log.warning("dependency timeout on %s %s: %s", request.method, request.url.path, exc)
            return JSONResponse({"error": "unavailable", "message": "temporarily overloaded, retry"},
                                status_code=503, headers={"Retry-After": BUSY_RETRY_AFTER})
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"error": "internal", "message": "internal server error"}, status_code=500)

    @app.get("/healthz", tags=["ops"], summary="Liveness: the process is up (restart it if not)")
    async def healthz():  # on the event loop, not a worker thread: answers while every thread is on slow work
        return {"ok": True}

    @app.get("/readyz", tags=["ops"], summary="Readiness: can this instance serve traffic?")
    def readyz(response: Response):
        status = container.readiness.status()
        if not status["ready"]:
            response.status_code = 503  # load balancer: take this instance out of rotation
        response.headers["Cache-Control"] = "no-store"
        return status

    @app.post("/v1/uploads", status_code=201, tags=["uploads"], responses=ERRORS,
              summary="Start an upload: validate, dedupe, reserve quota, return presigned URL(s)")
    def init_upload(
        body: InitUploadBody,
        user: User = Depends(rate_limit("upload")),
        c: Container = Depends(get_container),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key", max_length=128),
    ):
        result = c.uploads.init_upload(user, body.model_dump(), idempotency_key)
        if result.get("deduplicated"):
            return JSONResponse(result, status_code=200)
        return result

    @app.get("/v1/files", tags=["files"], responses=ERRORS,
             summary="List files: mine, shared with me, or both (latest version of each)")
    def list_files(scope: Literal["all", "mine", "shared"] = "all",
                   status: Optional[Literal["processing", "ready", "failed"]] = None,
                   q: Optional[str] = Query(default=None, max_length=200, description="filename contains"),
                   sort: Literal["updated", "name"] = "updated",
                   limit: int = Query(default=50, ge=1, le=200), cursor: Optional[str] = None,
                   user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.uploads.list_files(user, scope=scope, status=status, q=q, sort=sort, limit=limit, cursor=cursor)

    @app.get("/v1/uploads", tags=["uploads"], responses=ERRORS,
             summary="Batch status for upload queues: ?ids=a,b,c (max 100)")
    def batch_status(ids: str = Query(..., max_length=3400), user: User = Depends(rate_limit("read")),
                     c: Container = Depends(get_container)):
        file_ids = [i.strip() for i in ids.split(",") if i.strip()]
        if any(len(i) != 32 or any(ch not in "0123456789abcdef" for ch in i) for i in file_ids):
            raise ValidationError("ids must be comma-separated file ids")
        return c.uploads.batch_status(user, file_ids)

    @app.post("/v1/uploads/{file_id}/cancel", tags=["uploads"], responses=ERRORS,
              summary="Cancel your own upload that hasn't completed")
    def cancel_upload(file_id: str = FileId, user: User = Depends(rate_limit("upload")),
                      c: Container = Depends(get_container)):
        return c.uploads.cancel(user, file_id)

    @app.get("/v1/uploads/{file_id}", tags=["uploads"], responses=ERRORS,
             summary="Status; for pending multipart uploads, uploaded parts + URLs for missing parts")
    def get_upload(file_id: str = FileId, user: User = Depends(rate_limit("read")),
                   c: Container = Depends(get_container)):
        return c.uploads.status(user, file_id)

    @app.post("/v1/uploads/{file_id}/complete", status_code=202, tags=["uploads"], responses=ERRORS,
              summary="Finalize: verify size + checksum, then hand off to the pipeline")
    def complete_upload(file_id: str = FileId, user: User = Depends(rate_limit("upload")),
                        c: Container = Depends(get_container)):
        return c.uploads.complete(user, file_id)

    @app.get("/v1/files/{file_id}/download", tags=["files"], responses=ERRORS,
             summary="Short-lived download URL (only after the file passed scanning)")
    def download(file_id: str = FileId, version: Optional[int] = Query(default=None, ge=1),
                 user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.uploads.download_url(user, file_id, version)

    @app.delete("/v1/files/{file_id}", status_code=202, tags=["files"], responses=ERRORS,
                summary="Delete; index and storage are purged asynchronously")
    def delete_file(file_id: str = FileId, user: User = Depends(rate_limit("read")),
                    c: Container = Depends(get_container)):
        return c.uploads.delete(user, file_id)

    @app.get("/v1/me", tags=["account"], responses=ERRORS, summary="Who am I, and my organisation's plan")
    def me(request: Request, user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        ident: Identity = request.state.identity
        t, a = ident.tenant, ident.account
        return {"user": {"user_id": a.user_id, "email": a.email, "display_name": a.display_name,
                         "is_admin": ident.is_admin,
                         # only where the platform routes exist (the operator console's API)
                         "is_platform_admin": ident.is_platform_admin and c.settings.platform_api_enabled},
                "tenant": {"tenant_id": t.tenant_id, "name": t.name, "plan": t.plan,
                           "quota_bytes": t.quota_bytes,
                           "used_bytes": c.uploads.used_bytes(user)}}

    @app.get("/v1/files/{file_id}/shares", tags=["sharing"], responses=ERRORS,
             summary="List who a file is shared with (owner only)")
    def list_shares(file_id: str = FileId, user: User = Depends(rate_limit("read")),
                    c: Container = Depends(get_container)):
        return c.sharing.list(user, file_id)

    @app.post("/v1/files/{file_id}/shares", status_code=201, tags=["sharing"], responses=ERRORS,
              summary="Share with a user in the same organisation, by email (owner only)")
    def add_share(body: ShareBody, file_id: str = FileId, user: User = Depends(rate_limit("upload")),
                  c: Container = Depends(get_container)):
        result = c.sharing.share(user, file_id, body.model_dump())
        return result if result["created"] else JSONResponse(result, status_code=200)  # 200: role update / no-op

    @app.delete("/v1/files/{file_id}/shares/{user_id}", tags=["sharing"], responses=ERRORS,
                summary="Revoke a share (owner only)")
    def remove_share(file_id: str = FileId, user_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                     user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
        return c.sharing.unshare(user, file_id, user_id)

    @app.get("/v1/search", tags=["search"], responses=ERRORS,
             summary="Hybrid (BM25 + kNN, RRF-fused) search over the caller's visible files")
    def search(
        q: str = Query(default="", max_length=512),
        k: int = Query(default=10, ge=1, le=50),
        mode: Literal["hybrid", "lexical", "vector"] = "hybrid",
        types: Optional[str] = Query(default=None, description="comma-separated: pdf,docx,text,markdown"),
        owner: Optional[str] = Query(default=None, description="only files owned by this user id"),
        scope: Literal["all", "mine", "shared"] = "all",
        after: Optional[str] = Query(default=None, description="uploaded on/after YYYY-MM-DD"),
        before: Optional[str] = Query(default=None, description="uploaded before YYYY-MM-DD"),
        facets: bool = Query(default=False, description="include type/owner counts"),
        cursor: Optional[str] = Query(default=None, max_length=200,
                                      description="next page: the previous response's next_cursor"),
        user: User = Depends(rate_limit("search")),
        c: Container = Depends(get_container),
    ):
        filters = SearchFilters.parse(types=types, owner=owner, scope=scope, after=after, before=before)
        return c.search.search(user, q, k, mode, filters=filters, facets=facets, cursor=cursor)

    @app.post("/v1/ask", tags=["search"], responses={**ERRORS, 503: {"model": ErrorBody}},
              summary="Answer a question from your documents, with citations")
    def ask(body: AskBody, user: User = Depends(rate_limit("ask")), c: Container = Depends(get_container)):
        filters = SearchFilters.parse(types=body.types, owner=body.owner, scope=body.scope,
                                      after=body.after, before=body.before)
        return c.ask.ask(user, body.question, filters)

    # ---------------------------------------------------------------- versions
    @app.post("/v1/files/{file_id}/versions", status_code=201, tags=["versions"], responses=ERRORS,
              summary="Upload a new version (owner or editor). If-Match: <latest version> prevents lost updates")
    def new_version(
        body: InitUploadBody,
        file_id: str = FileId,
        user: User = Depends(rate_limit("upload")),
        c: Container = Depends(get_container),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key", max_length=128),
        if_match: Optional[str] = Header(default=None, alias="If-Match"),
    ):
        expected = None
        if if_match is not None:
            try:
                expected = int(if_match.strip().strip('"'))
            except ValueError:
                raise ValidationError("If-Match must be a version number") from None
        result = c.uploads.new_version(user, file_id, body.model_dump(), idempotency_key, expected)
        if result.get("unchanged"):
            return JSONResponse(result, status_code=200)
        return result

    @app.get("/v1/files/{file_id}/versions", tags=["versions"], responses=ERRORS,
             summary="Version history (owner or editor)")
    def list_versions(file_id: str = FileId, user: User = Depends(rate_limit("read")),
                      c: Container = Depends(get_container)):
        return c.uploads.versions(user, file_id)

    @app.post("/v1/files/{file_id}/versions/{version}/restore", status_code=201, tags=["versions"],
              responses=ERRORS, summary="Make an old version current again (as a new version)")
    def restore_version(file_id: str = FileId, version: int = Path(..., ge=1),
                        user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
        return c.uploads.restore(user, file_id, version)

    @app.delete("/v1/files/{file_id}/versions/{version}", tags=["versions"], responses=ERRORS,
                summary="Delete one non-current version (owner only)")
    def delete_version(file_id: str = FileId, version: int = Path(..., ge=1),
                       user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
        return c.uploads.delete_version(user, file_id, version)

    # ---------------------------------------------------------------- audit
    @app.get("/v1/files/{file_id}/activity", tags=["audit"], responses=ERRORS,
             summary="Who did what to this file (owner or editor)")
    def file_activity(file_id: str = FileId, limit: int = Query(default=50, ge=1, le=200),
                      cursor: Optional[str] = None, user: User = Depends(rate_limit("read")),
                      c: Container = Depends(get_container)):
        return c.uploads.activity(user, file_id, limit=limit, cursor=cursor)

    @app.get("/v1/audit", tags=["audit"], responses=ERRORS,
             summary="Tenant audit log (needs the tenant admin role in the token)")
    def audit_log(request: Request,
                  file_id: Optional[str] = Query(default=None, pattern=r"^[0-9a-f]{32}$"),
                  # an operator's actions are recorded as platform:<id> (README "Audit log")
                  actor: Optional[str] = Query(default=None, pattern=r"^(platform:)?[A-Za-z0-9_-]{1,64}$"),
                  action: Optional[str] = Query(default=None, max_length=64),
                  since: Optional[float] = Query(default=None, description="unix seconds"),
                  until: Optional[float] = Query(default=None, description="unix seconds"),
                  limit: int = Query(default=50, ge=1, le=200), cursor: Optional[str] = None,
                  user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.audit.query(request.state.identity, file_id=file_id, actor_id=actor,
                             action=action, since=since, until=until, limit=limit, cursor=cursor)

    # ---------------------------------------------------------------- tenant admin (own tenant)
    UserId = Path(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")

    def ident(request: Request) -> Identity:
        return request.state.identity

    @app.get("/v1/admin/overview", tags=["admin"], responses=ERRORS, summary="Your organisation: plan, quota, counts")
    def admin_overview(request: Request, user: User = Depends(rate_limit("read")),
                       c: Container = Depends(get_container)):
        return c.tenant_admin.overview(ident(request))

    @app.get("/v1/admin/users", tags=["admin"], responses=ERRORS, summary="Users in your organisation")
    def admin_users(request: Request, status: Optional[Literal["active", "deactivated"]] = None,
                    q: Optional[str] = Query(default=None, max_length=100),
                    limit: int = Query(default=50, ge=1, le=200), cursor: Optional[str] = None,
                    user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.tenant_admin.list_users(ident(request), status=status, q=q, limit=limit, cursor=cursor)

    @app.post("/v1/admin/users/{user_id}/deactivate", tags=["admin"], responses=ERRORS)
    def admin_deactivate(request: Request, user_id: str = UserId, user: User = Depends(rate_limit("upload")),
                         c: Container = Depends(get_container)):
        return c.tenant_admin.set_user_status(ident(request), user_id, AccountStatus.DEACTIVATED)

    @app.post("/v1/admin/users/{user_id}/activate", tags=["admin"], responses=ERRORS)
    def admin_activate(request: Request, user_id: str = UserId, user: User = Depends(rate_limit("upload")),
                       c: Container = Depends(get_container)):
        return c.tenant_admin.set_user_status(ident(request), user_id, AccountStatus.ACTIVE)

    @app.post("/v1/admin/users/{user_id}/purge", tags=["admin"], responses=ERRORS, status_code=202,
              summary="Deactivate now; a job deletes everything the user owns (body: {confirm: <user id>})")
    def admin_purge(request: Request, body: PurgeBody, user_id: str = UserId,
                    user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
        return c.tenant_admin.purge_user(ident(request), user_id, body.confirm)

    @app.get("/v1/admin/usage", tags=["admin"], responses=ERRORS, summary="Daily usage for your organisation")
    def admin_usage(request: Request, days: int = Query(default=30, ge=1, le=400),
                    user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.tenant_admin.usage(ident(request), days)

    @app.get("/v1/admin/billing", tags=["admin"], responses=ERRORS,
             summary="Your organisation's metered usage: a period (so far, or frozen once closed) and closed periods")
    def admin_billing(request: Request, period: Optional[str] = Query(default=None, max_length=7),
                      user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
        return c.billing.tenant_view(ident(request), period)

    # ---------------------------------------------------------------- platform operators (all tenants)
    if container.settings.platform_api_enabled:
        TenantId = Path(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")

        @app.get("/v1/platform/tenants", tags=["platform"], responses=ERRORS)
        def platform_tenants(request: Request, q: Optional[str] = Query(default=None, max_length=100),
                             status: Optional[Literal["active", "suspended"]] = None,
                             limit: int = Query(default=50, ge=1, le=200), cursor: Optional[str] = None,
                             user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.platform_admin.list_tenants(ident(request), q=q, status=status, limit=limit, cursor=cursor)

        @app.get("/v1/platform/tenants/{tenant_id}", tags=["platform"], responses=ERRORS)
        def platform_tenant(request: Request, tenant_id: str = TenantId,
                            user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.platform_admin.get_tenant(ident(request), tenant_id)

        @app.patch("/v1/platform/tenants/{tenant_id}", tags=["platform"], responses=ERRORS,
                   summary="Change plan, quota, rate multiplier, retention or name")
        def platform_update(request: Request, body: TenantPatch, tenant_id: str = TenantId,
                            user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
            changes = body.model_dump(exclude_none=True)
            return c.platform_admin.update_tenant(ident(request), tenant_id, changes)

        @app.post("/v1/platform/tenants/{tenant_id}/suspend", tags=["platform"], responses=ERRORS)
        def platform_suspend(request: Request, tenant_id: str = TenantId,
                             user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
            return c.platform_admin.set_status(ident(request), tenant_id, TenantStatus.SUSPENDED)

        @app.post("/v1/platform/tenants/{tenant_id}/activate", tags=["platform"], responses=ERRORS)
        def platform_activate(request: Request, tenant_id: str = TenantId,
                              user: User = Depends(rate_limit("upload")), c: Container = Depends(get_container)):
            return c.platform_admin.set_status(ident(request), tenant_id, TenantStatus.ACTIVE)

        @app.get("/v1/platform/tenants/{tenant_id}/usage", tags=["platform"], responses=ERRORS)
        def platform_tenant_usage(request: Request, tenant_id: str = TenantId,
                                  days: int = Query(default=30, ge=1, le=400),
                                  user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.platform_admin.usage(ident(request), tenant_id, days)

        @app.get("/v1/platform/usage", tags=["platform"], responses=ERRORS, summary="Usage summed over all tenants")
        def platform_usage(request: Request, days: int = Query(default=30, ge=1, le=400),
                           user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.platform_admin.usage(ident(request), None, days)

        @app.get("/v1/platform/billing", tags=["platform"], responses=ERRORS,
                 summary="Every tenant's closed numbers for a period, linked and pushed or not")
        def platform_billing(request: Request, period: str = Query(..., max_length=7),
                             user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.billing.overview(ident(request), period)

        @app.get("/v1/platform/billing/export", tags=["platform"], responses=ERRORS,
                 summary="A period's closed meters and adjustments for every tenant, as CSV text")
        def platform_billing_export(request: Request, period: str = Query(..., max_length=7),
                                    user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.billing.export(ident(request), period)

        @app.get("/v1/platform/tenants/{tenant_id}/billing", tags=["platform"], responses=ERRORS)
        def platform_tenant_billing(request: Request, tenant_id: str = TenantId,
                                    period: Optional[str] = Query(default=None, max_length=7),
                                    user: User = Depends(rate_limit("read")), c: Container = Depends(get_container)):
            return c.billing.operator_view(ident(request), tenant_id, period)

        @app.post("/v1/platform/tenants/{tenant_id}/billing/adjustments", tags=["platform"], responses=ERRORS,
                  status_code=201, summary="Correct a closed period: recorded apart with its reason, audited")
        def platform_billing_adjustment(request: Request, body: AdjustmentBody, tenant_id: str = TenantId,
                                        user: User = Depends(rate_limit("upload")),
                                        c: Container = Depends(get_container)):
            return c.billing.add_adjustment(ident(request), tenant_id, body.period, body.meter, body.amount,
                                            body.reason)

    return app
