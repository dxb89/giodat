# CLAUDE.md — searchsvc

Multi-tenant document search: direct-to-storage uploads → ingestion pipeline
(scan → extract → chunk → embed → index) → hybrid search, ask-your-documents,
versioning, sharing, audit log. Python 3.14, FastAPI, Kafka, Postgres,
Elasticsearch 8.15, SeaweedFS (S3 API), Redis, ClamAV. See `README.md` for the
user-facing description, `docs/DESIGN_LOG.md` for why things are the way they are, and
`docs/RUNBOOK.md` for recovering from outages (update it when a recovery path changes).

## Commands

```bash
uv sync                                      # exactly what uv.lock pins (make lock regenerates locks)
uv run pytest tests/unit tests/integration   # memory + Postgres backends (see "Tests" below)
make lint && make typecheck                  # ruff + ty (config in pyproject.toml; CI runs both); make check = both + tests
SEARCHSVC_TEST_BACKENDS=memory uv run pytest # fast: in-memory only
TEST_DATABASE_URL=postgresql://postgres:dev@localhost:5432/postgres uv run pytest tests/unit tests/integration
                                             # Postgres variants via the compose DB (no Docker access needed; uses its own temp DB)
make up                                      # locks, then docker compose up (migrate service runs first)
python -m searchsvc migrate [--status|--check|--baseline N]   # schema migrations
make e2e                                     # = E2E_API_URL=... uv run pytest tests/e2e -m e2e; needs the stack, no sudo
python -m searchsvc token --user alice --tenant acme --email a@acme.test   # dev JWT
python -m searchsvc admin --help             # tenant/user admin (run inside an app container)
npm install && npm test && npm run typecheck && npm run lint   # JS workspaces: packages/shared, apps/web, apps/admin-web
npm run dev -w apps/web                      # user app on :3001 (admin console: -w apps/admin-web, :3000; compose: tenant :3000, operator :3002)
make web-e2e                                 # Playwright browser tests against the running stack
make admin-e2e                               # admin console Playwright suite (apps/admin-web/e2e)
docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d   # SSO via a mock OIDC provider (dev login off)
```

**Tests prove the change:** a bug fix starts with a test that reproduces the bug and fails; new behaviour gets a
test that fails without the change (check it: revert the fix, run the test, restore). A refactor (no behaviour
change) keeps the existing tests green without editing their assertions; that's its proof only if they cover it:
break the refactored code on purpose and see a test fail, and if none does, first add a test pinning today's
behaviour. Then run the unit + integration suite, `make lint` and `make typecheck` (TypeScript: `make web-test`).

## Layout

- `searchsvc/domain.py` — models, statuses, validation, pure helpers (no I/O)
- `searchsvc/ports.py` — interfaces; every adapter implements one
- `searchsvc/messages.py` — the event contract: every outbox message is built there (pure)
- Services: `uploads.py` (files, versions, roles), `finalizer.py` (verification,
  reconciler, outbox relay, housekeeping), `pipeline.py` (scan/extract/index/acl/delete
  stages), `search.py` (filters, facets, RRF, access check), `ask.py` (RAG, citations, LLM cap),
  `prompting.py` (pure: system prompt, fencing of untrusted text),
  `sharing.py`, `identity.py`, `audit.py`, `admin.py`, `ratelimit.py` (policy + IP guard; buckets via the `RateLimiter` port), `auth.py`
- `searchsvc/adapters/` — `memory.py` (reference implementation used by tests),
  `postgres.py`, `s3.py`, `kafka.py`, `elastic.py`, `clamav.py`, `llm.py` (Claude, extractive), `redis.py` (rate limiter), `extractors.py` (+ `extract_child.py`,
  the rlimit'd extraction subprocess; `extractor_server` = the no-network `extractor` service, `EXTRACT_SOCKET`), `embedder.py`
  (`HttpEmbedder` → the `embeddings` service, text-embeddings-inference; `HashingEmbedder` for tests)
- `searchsvc/bootstrap.py` — `Container` wires everything; `Container(settings, memory=True)` for tests;
  `stage_runner(name)` / `retrier()` build workers with the configured retry policy
- `searchsvc/worker.py` — `StageRunner` (quick retries → retry tier → DLQ), `RetryRelay` (the retrier;
  uses `Consumer.hold()` = pause + rewind a partition until due), `PeriodicRunner`
- `searchsvc/reindex.py` — rebuild the search index from Postgres + artifacts (`repo.list_indexed`, `chunk_documents`,
  `IndexAdmin` port: create / count / move the alias); `python -m searchsvc reindex --into chunks-v2 [--swap]`
- `searchsvc/api.py` — FastAPI routes; `__main__.py` — CLI (api / worker <stage> / relay / ...)
- `migrations/NNN_name.sql` + `searchsvc/migrate.py` — versioned migrations (`schema_migrations`,
  checksums, advisory lock, one transaction each; `-- migrate: no-transaction` opt-out, exactly one statement). Compose's
  `migrate` service runs them before anything else starts.
- `tests/pgfixture.py` — temporary Postgres (TEST_DATABASE_URL → local binaries → testcontainers)
- `pyproject.toml` + `uv.lock` (Python), `package-lock.json` (npm), `adapter/requirements.in` →
  hashed `requirements.txt`: builds install only locked versions; `renovate.json` keeps them current
- `adapter/` — SeaweedFS filer events → S3-style events; `files-proxy/` — nginx download origin;
  `observability/` — Prometheus config + alert rules (incl. consumer lag via the `kafka-exporter` service); `es/` — index mapping
- `tests/helpers.py` — `upload()`, `drain()` (runs the whole pipeline in memory), `AsgiClient`
- `searchsvc/admin.py` — AdminService (actions, CLI) / TenantAdmin (tenant_admin, own tenant) /
  PlatformAdmin (platform_admin, all tenants); `usage.py` — daily rollups + zero-filled series
- npm workspaces (root `package.json`): `packages/shared` (`@searchsvc/shared`: `./http`, `./format`,
  `./types`, `./upload`, `./oidc`, `./auth` (dev tokens, dev-login switch, session token check) — framework-free, strict-tsc'd and unit-tested with `tsx --test`)
- `packages/shared/src/upload/` — `UploadQueue` state machine (hash → init → POST/multipart transfer →
  complete → batched status polling; progress-only changes emit at most every 100 ms, unchanged items keep
  their snapshot object so `UploadRow` (`React.memo`) skips them), `transport.ts` (XHR), `store.ts` (IndexedDB resume), `errors.ts`
  (reason_code → message). `queue.test.ts` drives it against a fake server/transport.
- `apps/web/` — end-user Next.js 15 app (:3001): upload widget, my files, shared, file detail
  (versions/sharing/activity), search with facets, ask. `app/actions.ts` = all server actions.
- `apps/web/e2e/` — Playwright specs + `fixtures.ts` (dev-login, `uniqueWord()`, `expectUpload()`,
  `searchUntilFound()`). Every test is a fresh user in a fresh tenant; selectors are roles/labels/headings
  plus a few class names (`.upload-row`, `.results`, `.answer`, `.share-list`). Rename those → update fixtures.
- `.github/workflows/ci.yml` — lock files present/up to date, unit + integration (Postgres required),
  npm test/typecheck/lint/build; `e2e.yml` — compose up, then pytest e2e + Playwright on every PR
- `apps/admin-web/` — Next.js 15 + Auth.js v5 admin console; same BFF pattern. Compose runs it as the tenant
  console (`admin-web`, :3000, public API) and the operator console (`operator-web`, :3002, `api-internal`,
  `SESSION_MAX_AGE_S`=7200); its Playwright suite uses both (`ADMIN_URL`, `OPERATOR_URL`)
- `docker-compose.oidc.yml` + `oidc/config.json` — opt-in overlay: mock OIDC provider at `http://oidc.localhost:8090/default`
  (same URL for browser and containers), API on its JWKS, web apps on SSO; the API takes one key source, so dev login is off there.
  A second issuer (`/staff`, tenant `platform`, role `platform_admin`) stands in for the staff IdP: `api-internal` + `operator-web` only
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
   Search and ask must always go through `retrieve()`. Queries and chunks are embedded by one model: the index
   records it (`_meta`), `EmbeddingCheck` turns vector search off on a mismatch; a model change = `reindex --swap`.
   Every slow handler has a time budget that fits STUCK_AFTER_S and Kafka's poll interval (`OCR_BUDGET_S`,
   `EMBED_BUDGET_S`, validated in `Settings`): past it, degrade (no OCR / no vector), never run on. Facet counts are recounted against
   `visible_file_ids` too (buckets carry file ids). Search fans out on `SearchService.pool`:
   tasks must never submit to the pool themselves (deadlock), and use `_spawn` (keeps trace ids).
4. **Security filters are built server-side** from the authenticated user (`SearchFilters.to_index_filters`).
   Never accept tenant/owner/ACL filters from the client as-is.
5. **`current_version` only moves forward and only on INDEXED.** A failed new version never replaces a good one.
6. **Quota**: bytes reserved on create/create_version, released on live→dead transitions,
   all inside the same transaction (`tenants.used_bytes`).
7. **Untrusted content**: uploaded files are hostile (scan before extract; extractor runs in a
   rlimit'd subprocess in the no-network `extractor` container: never parse in a service with credentials; downloads only from the separate origin with `Content-Disposition: attachment`).
   Document text sent to the LLM is fenced (`prompting.py`) and citations are validated (`ask.py`).
7b. **Credentials per service** (README "Credentials per service"): only `api`/`api-internal` get `JWT_SECRET`,
    `ANTHROPIC_API_KEY` (`x-api-env`); app services connect as the `searchsvc_app` role (no DDL; new tables get its
    grants by default privileges), only `migrate` as the owner; storage keys are per service and bucket-scoped
    (`seaweedfs/s3.json`). A new service or bucket access means an entry there; `test_deploy_config.py` checks it.
8. **Users who can't see a file get 404; users who can see it but lack permission get 403.**
9. The **memory adapters mirror Postgres semantics exactly**. When you change a repo method,
   change `adapters/memory.py` and `adapters/postgres.py` together; the shared suite checks both.
   **Migrations**: never edit one that's been applied (checksums refuse it); add a new file.
   Keep them backward compatible with the running release (expand now, contract in a later one):
   `migrate` runs before new code rolls out.
10. Audit: data-returning reads (download, search, ask) fail closed if the audit write fails.
11. **Platform (cross-tenant) routes exist only when `PLATFORM_API_ENABLED=true`** (internal instance).
    Tenant-admin code must always scope by the caller's tenant (`TenantAdmin._target`).
    The admin console runs twice: `admin-web` (tenant console, public `api`, internet-facing) and
    `operator-web` (operator console, `api-internal`, internal only, staff IdP). Never point an
    internet-facing app at `api-internal`; in production `api-internal` trusts only the staff IdP,
    with `JWT_SUBJECT_PREFIX` (user ids are global and bound to one tenant: staff and customer `sub`s must not collide).
    `/v1/me` reports `is_platform_admin` only where the platform routes exist.
11b. **Ops surface:** `/healthz` = liveness, `/readyz` = readiness (`health.py`). Only `READY_REQUIRED`
    (default Postgres) makes an instance unready; shared deps report "degraded" (making them required
    turns e.g. an ES outage into a full API outage). `/readyz` must never return error text.
    `/metrics` lives on `METRICS_PORT`, not the API port; `/docs` only with `API_DOCS_ENABLED`.
    Per-IP limits run **before** token verification (`IpGuard`, `api.ip_guard` middleware); keep
    limiter I/O off the event loop (`anyio.to_thread`). Client IP = rightmost non-`TRUSTED_PROXIES`
    hop of X-Forwarded-For; web apps forward the browser's IP (`withClientIp` in their `lib/api.ts`):
    only the *last* hop (`forwardedClientIp`), because Next.js keeps a browser-sent X-Forwarded-For.
    So a proxy in front of the web apps must *replace* it (`$remote_addr`, `deploy/edge-nginx.conf`).
12. **Next apps:** API tokens stay server-side (server components/actions only; `/api/auth/session`
    is blocked in `middleware.ts`). Never call the API from client components; the only browser→
    elsewhere traffic is file bytes to storage (presigned) and downloads from the download origin.
13. **Upload engine:** one idempotency key per queued item, reused across retries (a retried init never
    makes a second file); the SHA-256 drives server-side dedupe;
    an expired presign (403) is re-signed, not failed; a version is "ready" only when
    `current_version >= mine`; new versions always send `If-Match` (409 → `conflict` state, never
    overwrite). File lists show the latest version; `reason_code` (not `reason`) drives UI messages.
    Dedupe (`find_dedupe`) only matches *finished* uploads that are their file's current version
    (or the file has none yet); re-adding your own unfinished upload
    (same name + hash, still pending) resumes it (`find_pending_upload` → `_resume_body`).
14. `NEXT_PUBLIC_*` and the CSP origins in `next.config.mjs` are **baked in at build time** (compose
    passes them as build args); keep `NEXT_PUBLIC_MAX_UPLOAD_BYTES` equal to the API's `MAX_FILE_BYTES`.
15. **An expired login pauses uploads; it never fails or redirects them.** Upload server actions use
    `apiForUploads` (401 `session_expired`, no redirect); `middleware.ts` lets server-action POSTs
    through without a session; the queue parks items as `paused` and stops polling until
    `resumeAfterSignIn()`. Re-auth happens in a popup (`/login?expired=1&next=/signed-in` →
    `/signed-in` posts a message / BroadcastChannel) so the page and its in-memory files survive.
    OIDC tokens are refreshed in both apps' jwt callback via `updateSessionToken` in `@searchsvc/shared/oidc` (one refresh per
    refresh token per process, reused for 60 s: rotating tokens must never be presented twice). Both apps'
    `middleware.ts` run on the Node.js runtime so middleware and pages share that cache (`refresherFromEnv`
    keeps it on `globalThis`); on the edge runtime both would present the token and the IdP rejects one.

## Layered architecture

Check every code change against these layers (dependencies only point down):

```
entry points    api.py (routes: parse, call one service, shape the response), __main__.py (CLI, workers)
composition     bootstrap.py: the only place that picks adapters and wires services
services        uploads, finalizer, pipeline, search, ask, sharing, identity, audit, admin, usage, ...
ports           ports.py: the interfaces services use (repos, store, index, embedder, bus, ...)
adapters        adapters/*: implement a port; postgres + memory mirror each other (invariant 9)
domain (pure)   domain.py, messages.py, prompting.py; shared + dependency-free: config, obs, metrics
```

- `tests/unit/test_layers.py` enforces the import rules from the source (runs with the suite): the domain
  and ports stay pure; services never import an adapter or an infrastructure library (only `auth` may
  import `jwt`); adapters import only ports, domain and the shared modules; only `bootstrap` / `__main__`
  import adapters; no import cycles. Don't loosen a rule there to make a change pass: move the code instead.
- What the test can't see, check yourself: **business rules and authorisation live in services**, never in
  routes (a route calls one public service method: no `c.repo`, no `c.x._private()`; e.g. file activity
  goes through `UploadService.activity`, which checks the role). **File access has one policy:**
  `access.py` (`file_access` / `require_file`: 404 if they can't see it, 403 if they may not do it); every
  service checks through it. Role checks take the resolved `Identity` (`TenantAdmin`, `AuditService.query`),
  never a flag a route computed. A new external system means a port +
  an adapter (+ the memory twin), injected in `bootstrap.py`; a service needing another service gets it
  injected, and shared helpers live in their own module (like `embedding_check.py`), not in another service.
- Next apps: browser code reaches the API only through server actions; `lib/api.ts` is `server-only`
  (invariant 12).

## Design principles

Check changes against KISS, DRY, YAGNI, SOLID, separation of concerns and the Law of Demeter, with these
project rulings. **When they don't settle a case, or two of them pull in different directions, stop and
ask the user (the options, the trade-off, your recommendation): never decide silently.** Record the answer
here as a new ruling, so the question is asked once.

- **Separation of concerns:** a route checks the shape of its input and the shape of its response; a service
  holds the business rules and authorisation; an adapter does the I/O; pure modules (`domain`, `messages`,
  `prompting`) hold logic with no I/O. The import side is in "Layered architecture" (`test_layers.py`).
  *Ruling (2026-11-03):* reporting what this API instance offers is response shaping, not a business rule:
  `/v1/me`'s `is_platform_admin and platform_api_enabled` stays in the route (invariant 11).
- **Dependency inversion:** services depend on ports, which say what the service needs in its own terms
  (`FileRecord`, `ObjectInfo`, `Hit`), never an adapter's types (psycopg rows, boto3 or HTTP responses). Ports
  are split by what their users need (`FileRepo`, `DirectoryRepo`, `AdminRepo`, `AuditRepo`); a service takes the
  narrowest one that covers it. A new external system = a port + an adapter + its memory twin, wired in `bootstrap.py`.
- **KISS beats DRY, except for rules.** Merge duplicated code only when it is a rule that must change everywhere at
  once (access policy → `access.py`, ILIKE escaping → `_like()`, event shapes → `messages.py`, cursors →
  `domain.encode_cursor`). Plain code that only looks alike stays duplicated if a shared version would need
  parameters or flags to cover the variants.
- **Deliberate duplication, don't "fix":** the memory/Postgres repos (invariant 9); `Settings.from_env()` listing
  every variable by hand (greppable); per-route `Depends(rate_limit(...))`; the `limit + 1` pagination snippets (each
  has its own key shape); one-line store calls in each stage; `metrics.py` instead of `prometheus_client` (no dependency).
- **YAGNI:** no option, setting, port or abstraction without a caller today. A port with one real implementation is
  fine when tests use a fake in its place (`IndexAdmin`). Remove dead code when found (grep code, tests and config first).
  *Ruling (2026-11-03):* a port method used only by tests is fine when it is read-only and both repos implement
  it (`FileRepo.fetch_outbox`): tests inspect through public methods, not repo internals.
- **Deep modules over small ones:** judge a module by how much it hides compared with how wide its interface is,
  not by its line count (`UploadQueue`, `StageRunner`, `access.py`). Split when a group of methods has its own rules
  and state (in `UploadService`, versioning first), never only because a file is long. Avoid pass-through layers; the
  two in `UploadService` (`access`, `_require`) exist only as test hooks.
- **Law of Demeter for behaviour, not data:** call the collaborators you were given, never theirs (no
  `c.uploads.repo…`, no `self.search.index…`; inject what you need). Reading fields of records and settings
  (`rec.object_key`, `ident.user.tenant_id`, `self.s.topics.deleted`) is fine.
- **Each setting has one owner.** A value two services must agree on is defined once and shared, with a test that
  they agree (`test_deploy_config.py`): `x-extract-limits`, the `&max-file-bytes` anchor (the web build's
  `NEXT_PUBLIC_MAX_UPLOAD_BYTES`, invariant 14), the `&dev-jwt-*` anchors (the web apps' dev login), each retry
  tier's topic in `init-topics`. A rule both Python and TypeScript hold can't be one definition: keep both and
  test that they agree (`test_ts_sync.py`: reason codes, allowed file types).

## Security audits

Every security review or audit covers these seven server-side classes explicitly, one by one, and reports
"checked, nothing found" for a clean class so coverage is visible (audit 2026-11-03: 3 low findings, fixed;
SQL injection checked the same day, nothing found):

1. **Path traversal:** storage keys (built from validated ids only), filenames (display-only), API paths the
   web apps build from browser input (`buildUrl` refuses dot segments; still `encodeURIComponent` every id),
   the download proxy (`files-proxy` serves only the clean bucket).
2. **Access control:** tenant check first on every file route, roles (404 vs 403, invariant 8), shares and
   email lookups within the tenant, admin / platform scoping (invariant 11), search filters (invariants 3, 4).
3. **Authentication:** pinned JWT algorithms and required claims (`auth.py`), `email_verified`
   (`JWT_REQUIRE_EMAIL_VERIFIED`), dev switches that need two settings (`ALLOW_DEV_LOGIN` +
   `DEV_LOGIN_IN_PRODUCTION_BUILD`; `AUTH_MODE=dev-headers` + `ALLOW_INSECURE_DEV_HEADERS`), sessions (invariants 12, 15).
4. **SSRF:** every server-side request goes to a configured URL; no user value may reach a host or path prefix
   (no Next image optimizer, DOCX parsing doesn't resolve entities, parsing has no network).
5. **File upload:** pinned size/type/key in the presigned upload, re-hash + content sniffing + zip limits before
   scanning, ClamAV fails closed, parsing in the `extractor` sandbox (invariant 7), downloads as attachments.
6. **OS command injection:** no shell anywhere; subprocesses get fixed argument lists and no user strings.
7. **SQL injection:** every value is a bound parameter (`%s`). psycopg only accepts literal SQL and ty checks it
   (`make typecheck`): a query with user input in its text fails the build. The escape hatches are `_q()` in
   `postgres.py` (dynamic SQL from code constants and allowlisted column names: `_UPDATABLE`, `_TENANT_UPDATABLE`,
   `_ACCOUNT_UPDATABLE`) and `_file_sql()` in `migrate.py` (the repo's migration files): review every call of
   both. ILIKE patterns escape `\`, `%`, `_`. Relatives: Elasticsearch gets JSON built with `json.dumps`
   (`multi_match`, never `query_string`), Redis gets keys and numbers as script arguments, not script text.

Dependency scan (2026-11-03): `pip-audit` on `uv export` (runtime + dev) and `adapter/requirements.txt`: none.
`npm audit`: `next-auth` beta.25 → beta.32 (`@auth/core` 0.41.3) for its email-provider / `getToken()` advisories
(neither used here). Left open, not exploitable here: `postcss` (high) bundled by Next 15 (8.4.31): build-time,
only our own CSS; the fix is Next 16 (major). Dev-only moderates (`minimatch` ReDoS via eslint, typescript-eslint,
openapi-typescript): tooling over our own files. Re-run: `uvx pip-audit -r <(uv export --frozen --no-dev
--no-emit-project --format requirements-txt) --no-deps --disable-pip` and `npm audit --omit=dev`.
Not covered: live exploit attempts.

## Conventions

- Business errors subclass `DomainError` (a `code`, no HTTP); the API maps types to statuses in
  `api.HTTP_STATUS` (add new types there). Auth/rate-limit/LLM errors are plain exceptions with a `code`,
  formatted by the same handler. Pipeline errors are
  `PermanentError` (mark failed / DLQ, no retry) vs anything else (retried).
- Metrics: add to `searchsvc/metrics.py` (dependency-free Prometheus registry); label by route
  *template*, never by ids.
- Logs: JSON via `obs.py`; pass structured fields with `extra=log_fields(...)`; trace ids propagate
  through outbox payloads automatically (`obs.stamp`).
- Config: add to `Settings` + `Settings.from_env()` in `config.py`; document in README.
- Keep services free of infrastructure imports; heavy client libs are imported lazily in adapters.
- TypeScript: `npm run typecheck` (tsc, strict) covers app code, `packages/shared` tests (`tsconfig.test.json`) and
  both e2e folders; `npm run lint` is ESLint 10 (type-aware typescript-eslint, Next.js, classic React hook rules,
  jsx-a11y). Untyped input (FormData, JWT claims, postMessage data) goes through `text()` / a type guard, never `String()`.
  `packages/shared` exports state their return types (`explicit-module-boundary-types`: the library's contract); app
  components and pages don't need them. `strict` already rejects untyped parameters, and `any` is banned.
- Types: ty checks `searchsvc`, `tests`, `adapter` with no ignores. In `searchsvc/` every parameter and return type
  is annotated (ruff `ANN`; an untyped parameter is unchecked by ty): except FastAPI route handlers (a return
  annotation becomes the response model) and `bootstrap.py`'s return types (whichever adapter is configured).
  Optional collaborators (`audit`, `usage`, `directory`) are typed via `TYPE_CHECKING` imports. Services that need more than `FileRepo` take
  `ports.Repo`; dynamic SQL in `postgres.py` goes through `_q()` (built from constants only); re-reading a record
  a request just wrote uses `UploadService._reload` (404 if deleted meanwhile), not a bare `repo.get(...).x`.

## Tests

- **The `c` fixture runs every service test against both repositories**: `MemoryRepo` and the
  real `PostgresRepo` on a temporary database migrated with the real migration tool. If you change
  a repo method, both variants must pass. Tests that inspect MemoryRepo internals are marked
  `@pytest.mark.memory_only` (avoid adding more; assert through public methods).
- CI sets `SEARCHSVC_REQUIRE_POSTGRES=1`, so the Postgres variants can't silently skip.
- `tests/unit/test_migrate.py` covers the tool and upgrading a database with data (005's move).
- Hybrid search always returns the nearest documents (no similarity cutoff), so browser tests check
  `expectNotInResults` (a word absent from results), not "No matches.", unless the user has no documents.

## Verified (2026-11-01; updated 2026-11-03)

2026-11-03: unit + integration 646 passed on both backends (the Postgres variants connect as the
`searchsvc_app` role); migrations 001–008; `make e2e` 30/30 and `make web-e2e` 13/13 (Chromium) against the
rebuilt stack with the `extractor`, `embeddings` and per-service credentials; the live index is `chunks-v3`
(e5 vectors). Embedding budget on the stack: a 3.7 MB text file (1,500 chunks) indexed in 356 s, 768 chunks
embedded within `EMBED_BUDGET_S`=180, 732 keyword-only, first- and last-chunk words both found (~4.3 chunks/s
for token-dense text; ~7 for prose-like text).

2026-11-01: the compose stack builds and starts; all 30 e2e tests (`tests/e2e/test_stack.py`) pass against it,
covering SeaweedFS presigned POST + multipart uploads, downloads via `files-proxy` (:8334) with
attachment/nosniff/sandbox headers, filer→Kafka events (`adapter/`), Kafka, Elasticsearch facets/filters,
ClamAV (EICAR), Redis rate limits, `/readyz` against every dependency, metrics off the API port, the IP
guard, storage CORS and the platform-API switch. Unit + integration: 563 passed on both backends with
real psycopg against Postgres 16 (then); migrations applied by the compose `migrate` service; the
FastAPI tests in `tests/unit/test_api.py` run. Both Next apps pass `npm run typecheck` and `npm run build`.
Playwright (`apps/web/e2e`): all 13 tests pass in Chromium against a local production build of `apps/web`
(`WEB_URL=http://localhost:5173`, an origin `seaweedfs/cors.json` allows) plus the stack, covering browser
uploads to SeaweedFS, Web Worker hashing, and the re-auth popup + `Next-Action` bypass with dev login.
All 39 (13 × Chromium, Firefox, WebKit) pass against the rebuilt `web` container (`npm run e2e:all -w apps/web`), again
after the Node.js-runtime middleware change, with `make e2e` 30/30;
WebKit skips the two download checks (`downloadsTextInline`: Linux WebKit shows text/plain attachments inline). Admin console (local build, dev login as tenant + platform admin): every page
(`/`, users, audit, usage, platform, platform/[tenant]) renders with its charts, no errors or 5xx.
Admin console Playwright (`apps/admin-web/e2e`, 4 tests × 3 browsers, 60/60 over 5 runs): role gating, deactivate/
activate/purge (typed confirm) with the API refusing the user and the audit log, tenant settings + suspend enforced.
Consumer lag: Prometheus scrapes `kafka-exporter` (up); `kafka_consumergroup_lag_sum` per `searchsvc-*` stage group;
`ConsumerLagHigh` / `KafkaLagUnmonitored` loaded and healthy (`searchsvc-retrier` appears once it commits an offset).
CI: both workflows parse; their lock checks pass locally (with uv 0.12.19, not CI's pinned 0.11.32).

## Unverified

- The Anthropic API call in `adapters/llm.py` (`test_ask_end_to_end` passed, but not necessarily with
  `ANTHROPIC_API_KEY` set; otherwise only a mocked HTTP session).
- `deploy/edge-nginx.conf` (not used by compose; never run through `nginx -t`; its web-app block that
  replaces `X-Forwarded-For` is untested). Compose exposes the web apps directly, so there a browser can
  still choose the forwarded address (local dev only).
- In a browser: folder drag-drop (`webkitGetAsEntry` can't be faked by Playwright; tests use the file
  input).
- OIDC refresh against a real IdP (refresh logic is unit-tested with a fake IdP; the Auth.js wiring isn't).
  With the mock-provider overlay (`docker-compose.oidc.yml`) SSO sign-in and quiet refresh work in both apps
  (local builds against the overlay stack, across two token expiries; refresh tokens rotate). Real IdPs differ.
  Several Next instances need sticky sessions for refresh dedupe (see `packages/shared/src/oidc.ts`); the
  `deploy/edge-nginx.conf` web upstream does that (`hash $remote_addr consistent`), untested with real nginx.
- Consumer-lag alerts: fire/no-fire cases are unit-tested (`make alerts-test`), but they've never fired on real lag;
  the thresholds (over 100 messages for 15 min) are untuned until there's production traffic.
- Downloads in WebKit/Safari: skipped in the browser tests (see above); Safari on macOS is expected
  to honor `Content-Disposition: attachment`, untested.
- Search pages (`cursor`/`next_cursor`, the web app's "More results" link) and `ES_ROUTE_BY_TENANT`:
  unit-tested (memory index, fake ES session) only, not yet against the stack or real Elasticsearch.
- `reindex`: unit-tested on both repos (a rebuild equals what the pipeline indexed; count check; fake ES
  session for create/alias/count). Against the stack: a rebuild matched the live index (1202 chunks, same ids;
  it repaired 2 ACLs left stale by the bug fixed in eb6c570), and `--swap` moved the alias in the container. Then
  compose's `init-es` re-added chunks-v1 (fixed: it skips when the alias exists; `make e2e` 30/30 and `make web-e2e`
  13/13 on chunks-v2 after that). `--route-by-tenant` not run.
- The `embeddings` service (text-embeddings-inference `cpu-1.9.4`, `multilingual-e5-small`): runs in the stack;
  `reindex --swap` to `chunks-v3`, `/readyz` embedder ok, `make e2e` 30/30, `make web-e2e` 13/13; `/info` and batch
  timings measured against it. Search quality on real documents, and multilingual queries, not evaluated.
- The tenant/operator console split: the Playwright suite against both consoles passes on the compose stack
  (2026-11-03, `make admin-e2e` 5/5 in Chromium, dev login, after the `next-auth` beta.32 upgrade); the OIDC overlay's
  sign-in (incl. the `staff` issuer) hasn't been run since the split or the upgrade.
- The CI workflows (`ci.yml`, `e2e.yml`) have never run: the repo has no remote. `ci.yml` triggers
  pushes on `main`, but the working branch is `master`. Not linted with `actionlint`.
- Reconciler backlog vs lost (`repo.progressed_past`, `backlog` count): unit-tested on both repos with fake
  clocks; a real backlog longer than `STUCK_AFTER_S` x `MAX_STAGE_ATTEMPTS` hasn't run on the stack.
- OCR in the sandbox (`SandboxedOcr`): `make e2e` passed against the rebuilt stack (its facet test goes through OCR);
  the real-tesseract unit test skips where tesseract isn't installed (it isn't on the dev host).
- Per-service credentials (2026-11-03): unit + integration pass as the `searchsvc_app` role; `make e2e` and
  `make web-e2e` pass against the stack with the scoped SeaweedFS identities.
- The `extractor` container (no network, Unix socket): `make e2e` (30/30) and `make web-e2e` pass against the rebuilt
  stack with `--concurrency 1`. Sharing one extractor between scaled extract workers (`--concurrency N`, "busy" →
  retried) is unit-tested only.

## Open items / next steps

- Design review 2026-11-02 (`docs/DESIGN_REVIEW_2026-11.md`), in its priority order: 1 extraction blast radius
  (**done**: OCR in the sandbox, per-service credentials (migration 008, `x-api-env`, `seaweedfs/s3.json`), parsing in
  the no-network `extractor` container; left for production: gVisor); 2 LLM concurrency cap: **done** (`ASK_MAX_CONCURRENT`);
  3 a `reindex` command: **done** (`reindex.py`, README "Rebuilding the search index");
  5 a real embedding service: **done** (`embeddings` service, `multilingual-e5-small`, README "Embeddings"; per-file
  `EMBED_BUDGET_S`); still open: 4 partition the audit log, 6 PgBouncer / read replica, 7 shared identity
  invalidation, Redis refresh cache, purge as a job (4, 6, 7: when load shows it); 8 recovery runbook: **done**
  (`docs/RUNBOOK.md`; its "Gaps": no orphaned-object sweep, no retry-a-failed-file or DLQ-replay command).
- Search quality: `make search-eval` (12 docs EN/DE, 22 queries). Baseline 2026-11-03, hit@1 keyword 55% / vector
  86% / hybrid 82%; cross-lingual 0 / 50 / 50%. Open: hybrid trails vector alone (RRF gives a wrong keyword match
  equal weight), and "Wie viele Urlaubstage habe ich?" misses the English leave policy in every mode. Grow the
  corpus with real documents before tuning fusion weights.

- Next apps: in-browser PDF preview.
- Decided against for now: upload notifications over SSE. Polling is per tab, only while uploads process,
  batched (≤100 ids) and backs off 1.5→10 s; SSE would need Postgres NOTIFY, an async streaming API endpoint,
  a Next relay and a fallback. Revisit only if real polling load shows up.
- OIDC: a token refresh against a real IdP is still unchecked (use the mock-provider overlay first, then
  your IdP). Several instances of either Next app need sticky sessions (refreshes are deduplicated per
  process; an IdP that rotates refresh tokens may sign a user out if two instances present one): the
  edge-nginx example is sticky; other front ends need their own affinity, or move the refresh cache to Redis.
- Deferred until production data shows a need: a dedicated index (behind a per-tenant alias) for the few
  largest tenants, everyone else on the shared routed index (`ES_ROUTE_BY_TENANT`). Trigger: one tenant
  holds over ~10–20% of the chunks, or one shard is much larger/busier than the rest (`_cat/shards`,
  per-shard search latency). Not per-tenant aliases for everyone (cluster metadata grows with tenants).
- **Production deployment config (task, not started; target platform undecided: Kubernetes/Helm, ECS, …):** the repo
  has only the dev compose file and the untested `deploy/edge-nginx.conf`. Needed: manifests per service carrying the
  per-service credentials and env split from compose; the extract sandbox with no network and gVisor (`runsc`) or
  Firecracker; secrets from a secret store (not env files); the README "Production swaps" (JWKS/RS256 auth, S3 with
  bucket notifications instead of SeaweedFS + `adapter/`, CDN download domain, managed Kafka/Postgres/ES/Redis);
  `migrate` as a pre-deploy job; `api-internal` + `operator-web` on an internal network only (invariant 11).
- Artifacts in their own bucket (parked behind the no-network sandbox): the extract worker's storage key can write
  all of `uploads-clean`, so a worker compromise could replace a scanned file that others download. With an
  `uploads-artifacts` bucket it would only read clean files. Touches the API's dedupe copy, index, deleter and existing
  artifacts (move, or read both during a transition).
- Production swaps listed in README (JWKS auth, S3 + bucket notifications, CDN download domain,
  managed Kafka/Postgres/ES/Redis, gVisor sandbox for extraction).
- Product ideas not built yet: connectors (Drive/SharePoint/Slack), share links, groups/teams,
  SCIM, retention/legal hold, PII detection, webhooks/API keys, usage metering, reranker.
