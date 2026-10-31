# CLAUDE.md — searchsvc

Multi-tenant document search: direct-to-storage uploads → ingestion pipeline
(scan → extract → chunk → embed → index) → hybrid search, ask-your-documents,
versioning, sharing, audit log. Python 3.12, FastAPI, Kafka, Postgres,
Elasticsearch 8.15, SeaweedFS (S3 API), Redis, ClamAV. See `README.md` for the
user-facing description and `docs/DESIGN_LOG.md` for why things are the way they are.

## Commands

```bash
uv sync                                      # exactly what uv.lock pins (make lock regenerates locks)
uv run pytest tests/unit tests/integration   # memory + Postgres backends (see "Tests" below)
SEARCHSVC_TEST_BACKENDS=memory uv run pytest # fast: in-memory only
make up                                      # locks, then docker compose up (migrate service runs first)
python -m searchsvc migrate [--status|--check|--baseline N]   # schema migrations
E2E_API_URL=http://localhost:8000 pytest tests/e2e -m e2e # needs the stack; run from the host
python -m searchsvc token --user alice --tenant acme --email a@acme.test   # dev JWT
python -m searchsvc admin --help             # tenant/user admin (run inside an app container)
npm install && npm test && npm run typecheck      # JS workspaces: packages/shared, apps/web, apps/admin-web
npm run dev -w apps/web                      # user app on :3001 (admin console: -w apps/admin-web, :3000)
make web-e2e                                 # Playwright browser tests against the running stack
```

Always run the unit + integration suite after a change. Add tests with every change.

## Layout

- `searchsvc/domain.py` — models, statuses, validation, pure helpers (no I/O)
- `searchsvc/ports.py` — interfaces; every adapter implements one
- Services: `uploads.py` (files, versions, roles), `finalizer.py` (verification,
  reconciler, outbox relay, housekeeping), `pipeline.py` (scan/extract/index/acl/delete
  stages), `search.py` (filters, facets, RRF, access check), `ask.py` (RAG + LLM adapters),
  `sharing.py`, `identity.py`, `audit.py`, `admin.py`, `ratelimit.py`, `auth.py`
- `searchsvc/adapters/` — `memory.py` (reference implementation used by tests),
  `postgres.py`, `s3.py`, `kafka.py`, `elastic.py`, `clamav.py`, `extractors.py`, `embedder.py`
- `searchsvc/bootstrap.py` — `Container` wires everything; `Container(settings, memory=True)` for tests;
  `stage_runner(name)` / `retrier()` build workers with the configured retry policy
- `searchsvc/worker.py` — `StageRunner` (quick retries → retry tier → DLQ), `RetryRelay` (the retrier;
  uses `Consumer.hold()` = pause + rewind a partition until due), `PeriodicRunner`
- `searchsvc/api.py` — FastAPI routes; `__main__.py` — CLI (api / worker <stage> / relay / ...)
- `migrations/NNN_name.sql` + `searchsvc/migrate.py` — versioned migrations (`schema_migrations`,
  checksums, advisory lock, one transaction each; `-- migrate: no-transaction` opt-out). Compose's
  `migrate` service runs them before anything else starts.
- `tests/pgfixture.py` — temporary Postgres (TEST_DATABASE_URL → local binaries → testcontainers)
- `pyproject.toml` + `uv.lock` (Python), `package-lock.json` (npm), `adapter/requirements.in` →
  hashed `requirements.txt`: builds install only locked versions; `renovate.json` keeps them current
- `adapter/` — SeaweedFS filer events → S3-style events; `files-proxy/` — nginx download origin;
  `observability/` — Prometheus config + alert rules; `es/` — index mapping
- `tests/helpers.py` — `upload()`, `drain()` (runs the whole pipeline in memory), `AsgiClient`
- `searchsvc/admin.py` — AdminService (actions, CLI) / TenantAdmin (tenant_admin, own tenant) /
  PlatformAdmin (platform_admin, all tenants); `usage.py` — daily rollups + zero-filled series
- npm workspaces (root `package.json`): `packages/shared` (`@searchsvc/shared`: `./http`, `./format`,
  `./types`, `./upload` — framework-free, strict-tsc'd and unit-tested with `tsx --test`)
- `packages/shared/src/upload/` — `UploadQueue` state machine (hash → init → POST/multipart transfer →
  complete → batched status polling), `transport.ts` (XHR), `store.ts` (IndexedDB resume), `errors.ts`
  (reason_code → message). `queue.test.ts` drives it against a fake server/transport.
- `apps/web/` — end-user Next.js 15 app (:3001): upload widget, my files, shared, file detail
  (versions/sharing/activity), search with facets, ask. `app/actions.ts` = all server actions.
- `apps/web/e2e/` — Playwright specs + `fixtures.ts` (dev-login, `uniqueWord()`, `expectUpload()`,
  `searchUntilFound()`). Every test is a fresh user in a fresh tenant; selectors are roles/labels/headings
  plus a few class names (`.upload-row`, `.results`, `.answer`, `.share-list`). Rename those → update fixtures.
- `.github/workflows/e2e.yml` — compose up, then pytest e2e + Playwright on every PR
- `apps/admin-web/` — Next.js 15 + Auth.js v5 admin console (:3000); same BFF pattern
- Both Next apps build from the **repo root** context (`docker build -f apps/<app>/Dockerfile .`)

## Invariants — do not break these

1. **Every state change is a conditional transition** (`repo.transition(file_id, from_statuses, to, version=...)`)
   with outbox rows in the same transaction. Never publish to Kafka directly from a service.
2. **Every consumer is idempotent**: load the record, check its status, no-op if already done.
   Messages are at-least-once and may arrive out of order (retries overtake newer messages).
   **Never sleep/retry for long inside a handler or `StageRunner`**: transient failures go to the
   delayed retry topics (`RETRY_TIERS`, `worker-retrier`), so one bad message can't stall a
   partition. Retry bookkeeping rides in the value under `_retry` (stripped before the handler).
   The tiers must sum to < `STUCK_AFTER_S` (validated in `Settings.__post_init__`).
3. **Postgres is the source of truth for access.** Elasticsearch is eventually consistent;
   `SearchService.retrieve()` re-checks visibility and the current version for every result.
   Search and ask must always go through `retrieve()`. Facet counts are recounted against
   `visible_file_ids` too (buckets carry file ids). Search fans out on `SearchService.pool`:
   tasks must never submit to the pool themselves (deadlock), and use `_spawn` (keeps trace ids).
4. **Security filters are built server-side** from the authenticated user (`SearchFilters.to_index_filters`).
   Never accept tenant/owner/ACL filters from the client as-is.
5. **`current_version` only moves forward and only on INDEXED.** A failed new version never replaces a good one.
6. **Quota**: bytes reserved on create/create_version, released on live→dead transitions,
   all inside the same transaction (`tenants.used_bytes`).
7. **Untrusted content**: uploaded files are hostile (scan before extract; extractor runs in a
   rlimit'd subprocess; downloads only from the separate origin with `Content-Disposition: attachment`).
   Document text sent to the LLM is fenced and citations are validated (`ask.py`).
8. **Users who can't see a file get 404; users who can see it but lack permission get 403.**
9. The **memory adapters mirror Postgres semantics exactly**. When you change a repo method,
   change `adapters/memory.py` and `adapters/postgres.py` together; the shared suite checks both.
   **Migrations**: never edit one that's been applied (checksums refuse it); add a new file.
   Keep them backward compatible with the running release (expand now, contract in a later one):
   `migrate` runs before new code rolls out.
10. Audit: data-returning reads (download, search, ask) fail closed if the audit write fails.
11. **Platform (cross-tenant) routes exist only when `PLATFORM_API_ENABLED=true`** (internal instance).
    Tenant-admin code must always scope by the caller's tenant (`TenantAdmin._target`).
11b. **Ops surface:** `/healthz` = liveness, `/readyz` = readiness (`health.py`). Only `READY_REQUIRED`
    (default Postgres) makes an instance unready; shared deps report "degraded" (making them required
    turns e.g. an ES outage into a full API outage). `/readyz` must never return error text.
    `/metrics` lives on `METRICS_PORT`, not the API port; `/docs` only with `API_DOCS_ENABLED`.
    Per-IP limits run **before** token verification (`IpGuard`, `api.ip_guard` middleware); keep
    limiter I/O off the event loop (`anyio.to_thread`). Client IP = rightmost non-`TRUSTED_PROXIES`
    hop of X-Forwarded-For; web apps forward the browser's IP (`withClientIp` in their `lib/api.ts`).
12. **Next apps:** API tokens stay server-side (server components/actions only; `/api/auth/session`
    is blocked in `middleware.ts`). Never call the API from client components; the only browser→
    elsewhere traffic is file bytes to storage (presigned) and downloads from the download origin.
13. **Upload engine:** one idempotency key per queued item, reused across retries (a retried init never
    makes a second file); the SHA-256 drives server-side dedupe;
    an expired presign (403) is re-signed, not failed; a version is "ready" only when
    `current_version >= mine`; new versions always send `If-Match` (409 → `conflict` state, never
    overwrite). File lists show the latest version; `reason_code` (not `reason`) drives UI messages.
    Dedupe (`find_dedupe`) only matches *finished* uploads; re-adding your own unfinished upload
    (same name + hash, still pending) resumes it (`find_pending_upload` → `_resume_body`).
15. **An expired login pauses uploads; it never fails or redirects them.** Upload server actions use
    `apiForUploads` (401 `session_expired`, no redirect); `middleware.ts` lets server-action POSTs
    through without a session; the queue parks items as `paused` and stops polling until
    `resumeAfterSignIn()`. Re-auth happens in a popup (`/login?expired=1&next=/signed-in` →
    `/signed-in` posts a message / BroadcastChannel) so the page and its in-memory files survive.
    OIDC tokens are refreshed in the jwt callback via `@searchsvc/shared/oidc` (one refresh per
    refresh token per process, reused for 60 s: rotating tokens must never be presented twice).
14. `NEXT_PUBLIC_*` and the CSP origins in `next.config.mjs` are **baked in at build time** (compose
    passes them as build args); keep `NEXT_PUBLIC_MAX_UPLOAD_BYTES` equal to the API's `MAX_FILE_BYTES`.

## Conventions

- Business errors subclass `DomainError` (`code`, `http_status`); pipeline errors are
  `PermanentError` (mark failed / DLQ, no retry) vs anything else (retried).
- Metrics: add to `searchsvc/metrics.py` (dependency-free Prometheus registry); label by route
  *template*, never by ids.
- Logs: JSON via `obs.py`; pass structured fields with `extra=log_fields(...)`; trace ids propagate
  through outbox payloads automatically (`obs.stamp`).
- Config: add to `Settings` + `Settings.from_env()` in `config.py`; document in README.
- Keep services free of infrastructure imports; heavy client libs are imported lazily in adapters.

## Tests

- **The `c` fixture runs every service test against both repositories**: `MemoryRepo` and the
  real `PostgresRepo` on a temporary database migrated with the real migration tool. If you change
  a repo method, both variants must pass. Tests that inspect MemoryRepo internals are marked
  `@pytest.mark.memory_only` (avoid adding more; assert through public methods).
- CI sets `SEARCHSVC_REQUIRE_POSTGRES=1`, so the Postgres variants can't silently skip.
- `tests/unit/test_migrate.py` covers the tool and upgrading a database with data (005's move).

## Unverified (no Docker/DB/network where this was written)

Run `make e2e` first; expect fixes here:
- Postgres: the adapter and migrations 001–007 **were** run against Postgres 16 (whole suite, 499
  tests, plus the 005 upgrade with data), but through a minimal stand-in for psycopg (psycopg
  couldn't be installed). It inlines parameters as literals, so server-side parameter typing
  (`could not determine data type of parameter`) is untested until CI runs real psycopg.
- SeaweedFS: presigned POST policy support (fallback `UPLOAD_METHOD=put`), response-content-disposition
  overrides, signatures through `files-proxy` on :8334, filer→Kafka event format in `adapter/adapter.py`.
- Real Kafka (confluent-kafka), boto3 calls, redis-py with the Lua limiter (Lua itself is tested
  against a real redis-server), ClamAV container healthcheck, Elasticsearch facets/collapse/update_by_query.
- The Anthropic API call in `ask.py` (tested with a mocked HTTP session only).
- FastAPI-specific API tests (`tests/unit/test_api.py`) were skipped where written (FastAPI not installed).
- `apps/admin-web`: never `npm install`ed or built (no registry access). Only `lib/` was type-checked and
  unit-tested; pages/components/auth were syntax-checked only. Expect fixes on first `npm run typecheck`
  / `npm run build` (Auth.js v5 beta API details, recharts formatter types). Migration `006` unverified.
- `apps/web`: same — never built. Pages/components syntax-checked only; Web Worker bundling of
  `lib/hash.worker.ts`, folder drag-drop (`webkitGetAsEntry`), and XHR uploads to SeaweedFS with the
  CORS in `seaweedfs/cors.json` are untested in a browser. `packages/shared` is fully type-checked/tested.
- Migration `007` (`reason_code` column + listing indexes) and `list_files` SQL (cursor per sort).
- `/readyz` against the real dependencies (each `ping()`), the IP-guard middleware and docs/metrics
  switches over real FastAPI (logic is unit-tested; FastAPI tests skip here), `deploy/edge-nginx.conf`
  (never run through `nginx -t`), Next.js forwarding of `x-forwarded-for` (`next/headers`).
- Re-auth popup + `Next-Action` middleware bypass + OIDC refresh against a real IdP (refresh logic is
  unit-tested with a fake IdP; the Auth.js wiring isn't). Several Next instances need sticky sessions
  for refresh dedupe (see `packages/shared/src/oidc.ts`).
- Playwright suite (`apps/web/e2e`): type-checked and loads (`playwright test --list`, 12 tests × 3
  browsers, now 13 with `session.spec.ts`) but has never run against the stack. First run will likely need selector/timing fixes.
  The CI workflow is likewise unrun.

## Open items / next steps

- Kafka consumer-lag metrics (add kafka-exporter).
- Lock files: generate and commit them once (`make lock`; needs network). Builds fail without them.
- Next apps: OIDC token refresh, Playwright for the admin console, a mock OIDC
  provider in compose, in-browser PDF preview, upload notifications (SSE instead of polling).
- Search pagination (cursor), Elasticsearch routing by tenant for large deployments.
- Production swaps listed in README (JWKS auth, S3 + bucket notifications, CDN download domain,
  managed Kafka/Postgres/ES/Redis, gVisor sandbox for extraction, OCR inside the sandbox).
- Product ideas not built yet: connectors (Drive/SharePoint/Slack), share links, groups/teams,
  SCIM, retention/legal hold, PII detection, webhooks/API keys, usage metering, reranker.
