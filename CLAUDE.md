# CLAUDE.md — Giodat

Multi-tenant document search: direct-to-storage uploads → ingestion pipeline (scan → extract → chunk → embed →
index) → hybrid search, ask-your-documents, versioning, sharing, audit log. Python 3.14 (FastAPI) and TypeScript
(two Next.js 16 apps: the user app and the admin consoles); Kafka, Postgres, Elasticsearch 8.15, SeaweedFS (S3 API),
Redis, ClamAV; the no-network `extractor` sandbox (OCR via tesseract), the `embeddings` service
(text-embeddings-inference, multilingual e5), Claude for `ask`. Heading towards a content platform (DAM, generation,
orchestration): a direction, not decided work (ADR 21, `docs/adr/`).

Read before working: `docs/STATUS.md` (verified, open items, pending decisions) and `GLOSSARY.md` (the domain
words: use them in code, tests and docs). Also: `README.md` (user-facing),
`docs/adr/` (the decision records: why things are the way they are), `docs/RUNBOOK.md` (recovering from outages; update it when a
recovery path changes). This file holds rules only; history and status live in `docs/`.

## Commands

```bash
# setup
uv sync                                      # exactly what uv.lock pins; make lock regenerates the locks
npm install                                  # JS workspaces: packages/shared, apps/web, apps/admin-web
make hooks                                   # once: lint, types and the unit tests before a push of main

# before calling a change done (see "Tests prove the change" below)
TEST_DATABASE_URL=postgresql://postgres:dev@localhost:5432/postgres uv run pytest tests/unit tests/integration
                                             # against Postgres (the compose DB; its own temp database each run;
                                             # without TEST_DATABASE_URL: local binaries, then testcontainers)
make lint && make typecheck                  # ruff + ty; make check = both + tests
make web-test                                # TypeScript: npm test + typecheck + lint, all workspaces

# the stacks. Kind is the dev stack (closest to production: TLS, operators, OpenBao, NetworkPolicies, monitoring):
# verify changes there first. Compose is the second: when a change touches compose or its own features (load-ingest,
# the OIDC mock, CI's e2e.yml), and before a release. ONE AT A TIME (the machine can't hold both): stop kind
# (`docker stop lab-control-plane lab-worker lab-worker2`) before `make up`, `docker compose stop` before kind.
make kind-up                                 # build, push to the lab registry, push this tree as `lab`, terraform apply
                                             # (AUTO_APPROVE=1: no prompt), wait for Argo CD's sync (ADR 58)
make kind-e2e                                # the three suites below against kind, through port-forwards (ARGS="search-eval
                                             # load-probe": other targets the same way)
make kind-load-ingest / kind-oidc-refresh-check   # load-ingest and oidc-refresh-check on kind (refresh: TF_VAR_sso=true)
make kind-rollout-check                      # the APIs and web apps restart under traffic: no request may fail
make kind-restore-drill                      # Postgres restored from the backups outside the cluster, rows compared
make kind-load-probe                         # the overload probe through the edge (both API replicas): 429/503, never 500;
                                             # then the edge's own per-address limit must answer a /healthz flood
make kind-upgrade-drill [PREVIOUS=<ref>]     # back to the previous release's images, then this tree, under traffic
make up                                      # compose: build + start; the migrate service runs first. Rebuild after any
                                             # code or compose change: the stack tests below run against the built images
make e2e                                     # API end-to-end tests (needs a stack: compose, or kind via kind-e2e)
make web-e2e / make admin-e2e                # Playwright: user app / admin consoles (needs the stack)
make search-eval                             # search quality, keyword vs vector vs hybrid (needs the stack; not a test)
make load-ingest                             # behaviour under load: a long backlog ends with every file ready (~20 min)
make load-probe                              # behaviour under overload: search/ask answer 429/503 fast, never 500 (~2 min)
make oidc-refresh-check                      # two web instances behind a balancer keep an SSO user signed in (~4 min)
make logs                                    # follow the logs of the API and the main pipeline workers
make down                                    # DESTRUCTIVE: removes all volumes (data, embedding model cache)
docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d   # SSO via a mock OIDC provider (dev login off)

# tools
python -m giodat migrate [--status|--check|--baseline N]   # schema migrations (make migrate)
python -m giodat reindex --into chunks-vN [--swap]          # rebuild the search index (README)
python -m giodat token --user alice --tenant acme --email a@acme.test   # dev JWT
python -m giodat admin --help             # tenant/user admin (inside an app container)
make alerts-test                             # unit tests for the Prometheus alert rules
npm run dev -w apps/web                      # user app on :3001 (admin console: -w apps/admin-web, :3000;
                                             # compose: tenant console :3000, operator :3002)
```

**Tests prove the change:** a bug fix starts with a test that reproduces the bug and fails; new behaviour gets a
test that fails without the change (check it: revert the fix, run the test, restore). A refactor (no behaviour
change) keeps the existing tests green without editing their assertions; that's its proof only if they cover it:
break the refactored code on purpose and see a test fail, and if none does, first add a test pinning today's
behaviour. Then run the unit + integration suite, `make lint` and `make typecheck` (TypeScript: `make web-test`).

## Layout

**Python service** (`giodat/`, in the layers of "Layered architecture"):
- Entry points: `api.py` (FastAPI routes), `__main__.py` (CLI: api, workers, relay, reconciler, housekeeping,
  reindex, extractor, migrate, token, admin). Composition: `bootstrap.py` (`Container`; `Container(settings,
  memory=True)` for tests: memory doubles of the external systems, the repository Postgres's; `stage_runner(name)` /
  `retrier()` build workers).
- Services: `uploads.py` (files, versions, cancel, listing, activity), `access.py` (the file-access policy),
  `ending.py` (ending a version: the transition plus its cleanup), `outage.py` (a stage's workers report a
  dependency down, so an outage isn't counted as lost messages),
  `finalizer.py` (verification, reconciler, outbox relay, housekeeping), `pipeline.py` (scan / extract / index / acl /
  delete stages), `search.py` (filters, facets, RRF, access re-check), `embedding_check.py`, `ask.py` (RAG, citations,
  LLM cap), `sharing.py`, `identity.py`, `audit.py`, `admin.py` (`AdminService`, `TenantAdmin`, `PlatformAdmin`),
  `usage.py` (daily rollups), `ratelimit.py` (policy + IP guard), `auth.py`, `reindex.py`, `health.py` (readiness),
  `worker.py` (`StageRunner`, `RetryRelay`, `PeriodicRunner`).
- Ports: `ports.py`. Adapters (`adapters/`): `memory.py` (doubles of the external systems for tests: store, bus,
  index, scanner, limiters, billing provider; no repository), `postgres.py` (the repository),
  `s3.py`, `kafka.py`, `elastic.py`, `clamav.py`, `redis.py`, `llm.py` (Claude, extractive), `embedder.py`
  (`HttpEmbedder` → the `embeddings` service; `HashingEmbedder` for tests), `extractors.py` + `extract_child.py`
  (the sandbox; `extractor_server` = the no-network `extractor` service).
- Pure: `domain.py` (models, statuses, validation), `messages.py` (every outbox message), `prompting.py` (prompt,
  fencing). Shared: `config.py` (`Settings`), `obs.py` (JSON logs, trace ids), `metrics.py`.
- `migrations/NNN_name.sql` + `migrate.py`: versioned migrations (checksums, advisory lock, one transaction each;
  `-- migrate: no-transaction` opt-out, exactly one statement); compose's `migrate` service runs them first.

**Tests:** `tests/unit` (incl. the static `test_deploy_config.py`, `test_layers.py`, `test_ts_sync.py`, `test_docs.py`),
`tests/integration`, `tests/e2e` (`test_stack.py`; `search_quality.py` = `make search-eval`); `tests/helpers.py`
(`upload()`, `drain()` runs the pipeline in memory, `AsgiClient`); `tests/pgfixture.py` (temporary Postgres:
`TEST_DATABASE_URL` → local binaries → testcontainers).

**Web** (npm workspaces):
- `packages/shared` (`@giodat/shared`: `./http`, `./format`, `./types`, `./upload`, `./oidc`, `./auth`),
  framework-free and tested with `tsx --test`; `src/upload/` is the upload queue (`UploadQueue`, XHR transport,
  IndexedDB resume, reason messages).
- `apps/web`: the user app (:3001): upload, files, sharing, versions, activity, search, ask; `app/actions.ts` = all
  server actions. `apps/web/e2e`: Playwright + `fixtures.ts`; every test is a fresh user in a fresh tenant; selectors
  are roles/labels/headings plus `.upload-row`, `.results`, `.answer`, `.share-list` (rename those → update fixtures).
- `apps/admin-web`: the admin console, run twice by compose: the tenant console (`admin-web`, :3000, public `api`)
  and the operator console (`operator-web`, :3002, `api-internal`); its Playwright suite uses both.
- Both apps build from the repo root (`docker build -f apps/<app>/Dockerfile .`).

**Infrastructure:** `docker-compose.yml`; `docker-compose.oidc.yml` + `oidc/config.json` (opt-in mock OIDC provider,
a second `staff` issuer for the operator console); `seaweedfs/` (per-service identities `s3.json`, CORS, lifecycle
rules); `es/` (index mapping); `adapter/` (SeaweedFS filer events → S3-style events); `files-proxy/` (nginx download
origin); `observability/` (Prometheus config + alert rules); `deploy/edge-nginx.conf` (example edge, untested);
`deploy/k8s` (Kustomize manifests) + `deploy/terraform` (kind: Terraform for the platform, Argo CD deploys
`deploy/k8s/overlays/kind` from Gitea's `lab` branch; `SETUP.md` sets it up on a new machine) + `deploy/registry` (the
lab's registry and pull-through caches) + `deploy/openbao` (the lab's secret manager; ESO makes the cluster's Secrets
from it) + `deploy/tfstate` (Terraform's state bucket) + `deploy/pgbackups` (the backups store) + `deploy/llm` (the
model service, reached like Claude's API) + `deploy/oidc` (the IdP): the stores and services outside the cluster, each
on kind's Docker network.

**Locks and CI:** `uv.lock`, `package-lock.json`, `adapter/requirements.txt` (hashed); `renovate.json`;
`.github/workflows/ci.yml` (locks, unit + integration with Postgres, npm checks) and `e2e.yml` (stack + Playwright),
both on the disposable runner VM only (`deploy/ci-runner`: one job per boot, reset after each; never a developer's machine).

**Docs:** `README.md` (user-facing), `docs/adr/` (why, one record per decision), `docs/RUNBOOK.md` (outages), `docs/STATUS.md`
(verified / open), `docs/DESIGN_REVIEW_2026-11.md` and `docs/DESIGN_REVIEW_2026-11-19.md`; the folder READMEs (`deploy/terraform`, `deploy/k8s`,
`deploy/ci-runner`, `apps/web/e2e`) and `deploy/terraform/SETUP.md` (the kind dev stack on a new machine).

## Invariants — do not break these

1. **Every state change is a conditional transition** (`repo.transition(file_id, from_statuses, to, version=...)`)
   with outbox rows in the same transaction. Never publish to Kafka directly from a service.
2. **Every consumer is idempotent**: load the record, check its status, no-op if already done.
   Messages are at-least-once and may arrive out of order (retries overtake newer messages).
   **Never sleep/retry for long inside a handler or `StageRunner`**: transient failures go to the
   delayed retry topics (`RETRY_TIERS`, `worker-retrier`), so one bad message can't stall a
   partition. Retry bookkeeping rides in the value under `_retry` (stripped before the handler).
   The tiers must sum to < `STUCK_AFTER_S` (validated in `Settings.__post_init__`).
   Every slow handler has a time budget that fits STUCK_AFTER_S and Kafka's poll interval (`OCR_BUDGET_S`,
   `EMBED_BUDGET_S`, validated in `Settings`): past it, degrade (no OCR / no vector), never run on.
   A pipeline stage's dead letter (scan, extract, index) counts as a failed attempt (`StageRunner.on_dead_letter`
   → `Reconciler.count_dead_letter`), so a file that fails every time *while its dependencies answer* ends
   `failed`, even while other files flow. An outage never fails a file: while a stage's workers report a dependency
   down (`outage.py`), or Kafka doesn't answer, nothing is counted and waiting files resume afterwards.
   A stage that loses its conditional transition removes what it just wrote if the version is dead meanwhile
   (`_is_dead`).
3. **Postgres is the source of truth for access.** Elasticsearch is eventually consistent;
   `SearchService.retrieve()` re-checks visibility and the current version for every result.
   Search and ask must always go through `retrieve()`. Facet counts are recounted against
   `visible_file_ids` too (buckets carry file ids). Search fans out on `SearchService.pool`:
   tasks must never submit to the pool themselves (deadlock), and use `_spawn` (keeps trace ids).
4. **Security filters are built server-side** from the authenticated user (`SearchFilters.to_index_filters`).
   Never accept tenant/owner/ACL filters from the client as-is.
5. **`current_version` only moves forward and only on INDEXED.** A failed new version never replaces a good one.
6. **Quota**: bytes reserved on create/create_version, released on live→dead transitions,
   all inside the same transaction (`tenants.used_bytes`). A dead version's bytes don't outlive it: every ending
   (rejected, failed, expired, deleted, pruned, a whole-file delete) goes through `ending.py`, which attaches the
   cleanup in the same transaction. The one exception is content the scan rejected: it stays in the quarantine for
   inspection and expires after 30 days (`quarantine-lifecycle.json`), unless its version or file is deleted or its
   owner purged first (a delete takes the user's data everywhere). Otherwise failing uploads would be storage
   outside the quota.
7. **Untrusted content**: uploaded files are hostile (scan before extract; extractor runs in a
   rlimit'd subprocess in the no-network `extractor` container: never parse in a service with credentials; downloads only from the separate origin with `Content-Disposition: attachment`).
   Document text sent to the LLM is fenced (`prompting.py`) and citations are validated (`ask.py`).
7b. **Credentials per service** (README "Credentials per service"): only `api`/`api-internal` get `JWT_SECRET`,
    `ANTHROPIC_API_KEY` (`x-api-env`); app services connect as the `giodat_app` role (no DDL; new tables get its
    grants by default privileges), only `migrate` as the schema owner `giodat_owner`, which is not a superuser, and
    only `db-roles` as a superuser (ADR 67); storage keys are per service and bucket-scoped
    (`seaweedfs/s3.json`). A new service or bucket access means an entry there; `test_deploy_config.py` checks it.
8. **Users who can't see a file get 404; users who can see it but lack permission get 403.** One policy
   implements it: `access.py` (`file_access` / `require_file`).
9. **Repositories are tested against Postgres** (ADR 65): `PostgresRepo` is the one implementation, and every
   repository and service test runs on a real, migrated database. The memory adapters are doubles of external
   systems (storage, Kafka, Elasticsearch, ClamAV, Redis, the billing provider): they behave like those for what
   the tests use, and what needs the real one runs on the stack.
10. Audit: data-returning reads (download, search, ask, billing export) fail closed if the audit write fails;
    sharing, admin actions and billing adjustments write their event in the change's own transaction (the repo
    method's `audit` argument, ADR 68), so neither commits without the other.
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
    is blocked in `proxy.ts`). Never call the API from client components; the only browser→
    elsewhere traffic is file bytes to storage (presigned) and downloads from the download origin.
13. **Upload engine:** one idempotency key per queued item, reused across retries (a retried init never
    makes a second file); the SHA-256 and the name drive server-side dedupe (a renamed copy is a new file);
    an expired presign (403) is re-signed, not failed; a version is "ready" only when
    `current_version >= mine`; new versions always send `If-Match` (409 → `conflict` state, never
    overwrite). File lists show the latest version; `reason_code` (not `reason`) drives UI messages.
    Dedupe (`find_dedupe`) only matches *finished* uploads that are their file's current version
    (or the file has none yet); re-adding your own unfinished upload
    (same name + hash, still pending) resumes it (`find_pending_upload` → `_resume_body`).
14. `NEXT_PUBLIC_*` and the CSP origins in `next.config.mjs` are **baked in at build time** (compose
    passes them as build args); keep `NEXT_PUBLIC_MAX_UPLOAD_BYTES` equal to the API's `MAX_FILE_BYTES`.
15. **An expired login pauses uploads; it never fails or redirects them.** Upload server actions use
    `apiForUploads` (401 `session_expired`, no redirect); `proxy.ts` lets server-action POSTs
    through without a session; the queue parks items as `paused` and stops polling until
    `resumeAfterSignIn()`. Re-auth happens in a popup (`/login?expired=1&next=/signed-in` →
    `/signed-in` posts a message / BroadcastChannel) so the page and its in-memory files survive.
    OIDC tokens are refreshed in both apps' jwt callback via `updateSessionToken` in `@giodat/shared/oidc` (one refresh per
    refresh token, reused for 60 s: rotating tokens must never be presented twice; shared by the app's instances
    through Redis when `REDIS_URL` is set, encrypted with `AUTH_SECRET`, else per process). Both apps'
    `proxy.ts` (Next 16's middleware: always the Node.js runtime) and pages share that cache (`refresherFromEnv`
    keeps it on `globalThis`); on an edge runtime both would present the token and the IdP rejects one.
16. **Migrations**: never edit one that's been applied (checksums refuse it); add a new file.
    Keep them backward compatible with the running release (expand now, contract in a later one):
    `migrate` runs before new code rolls out.
17. **Queries and chunks are embedded by one model**: the index records it (`_meta`), and on a mismatch
    `EmbeddingCheck` turns vector search off, `/readyz` reports it and the index worker stops; a model change =
    `reindex --swap`.

## Layered architecture

Check every code change against these layers (dependencies only point down):

```
entry points    api.py (routes: parse, call one service, shape the response), __main__.py (CLI, workers)
composition     bootstrap.py: the only place that picks adapters and wires services
services        uploads, finalizer, pipeline, search, ask, sharing, identity, audit, admin, usage, ...
ports           ports.py: the interfaces services use (repos, store, index, embedder, bus, ...)
adapters        adapters/*: implement a port; the repository is Postgres's alone (invariant 9)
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
  an adapter (+ its memory double for tests), injected in `bootstrap.py`; a service needing another service gets it
  injected, and shared helpers live in their own module (like `embedding_check.py`), not in another service.
- Next apps: browser code reaches the API only through server actions; `lib/api.ts` is `server-only`
  (invariant 12).

## Design principles

KISS, DRY, YAGNI, SOLID, separation of concerns and the Law of Demeter, with this project's rulings (the
structure itself is in "Layered architecture"). **When these don't settle a case, or two principles conflict,
stop and ask the user: give the options, the trade-off and your recommendation; never decide silently.** Add
the answer to "Rulings" below.

- **Separation of concerns:** in code, a route checks the shape of its input and response, a service holds the
  rules and authorisation, an adapter does the I/O. Across the system: each deployable has one job and only the
  credentials it needs (invariant 7b); Postgres owns the data, while Elasticsearch, the artifacts and the rollups are
  derived and rebuildable; cross-cutting concerns have one home (`obs`, `metrics`, `ratelimit`, `AuditService`,
  `access.py`).
- **Separation of concerns within a class:** keep decisions apart from I/O, so a method reads "load, decide, write"
  with the deciding in pure functions (`chunk_pages`, `rrf`, `sniff_mime`, `messages.py`), which are tested
  directly; keep mechanism apart from policy (`StageRunner` retries, handlers decide; `IpGuard` decides, the
  `RateLimiter` counts). Separate first with pure functions and private helpers; make a new class only when a
  concern has its own state or its own reason to change (deep modules).
- **Dependency inversion:** ports speak the service's types (`FileRecord`, `Hit`), never an adapter's (psycopg rows,
  HTTP responses); a service takes the narrowest port that covers it, the combined `ports.Repo`
  only when no single port does.
- **KISS beats DRY, except for rules.** Merge duplicated code only when it is a rule that must change everywhere at
  once (e.g. `access.py`, `_like()`). Code that only looks alike stays duplicated if sharing it would need
  parameters or flags. Deliberately duplicated, don't "fix": `Settings.from_env()`,
  per-route `Depends(rate_limit(...))`, the `limit + 1` pagination snippets, `metrics.py`.
- **YAGNI:** nothing without a caller today. Dead code your change creates goes in the same change. Pre-existing
  dead code you notice: mention it, don't delete it in the current change (in this repo some code is reached only
  through strings or config, or kept on purpose: see Rulings); remove it in its own commit, after grepping code,
  tests, config and docs, once the user agrees or the task is a cleanup. Part of a public interface (API routes,
  CLI commands, env vars, exported TypeScript): always ask first, callers outside the repo can't be grepped.
- **Deep modules:** judge a module by what it hides compared with how wide its interface is, not by its length
  (`UploadQueue`, `StageRunner`). Split by job, when a group of methods has its own rules and state, never
  because a file is long. No pass-through layers.
- **Law of Demeter for behaviour, not data:** call the collaborators you were given, never theirs; reading fields
  of records and settings is fine.
- **Contracts change compatibly:** deploys aren't atomic, so any contract between deployables (outbox messages,
  the extractor protocol, the API, the web apps' server actions) expands first and contracts in a later release,
  like migrations (invariant 16).
- **Degrade, don't fail:** a new dependency or slow step comes with an answer for when it's down or over budget
  (serve what you can, report it, retry later); only data-returning reads and security fail closed (invariant 10).
- **Validate at the boundary:** check input from users and other processes where it enters (`validate_init`,
  `SearchFilters.parse`, `text()` in TypeScript); code past the boundary trusts it.
- **One owner per shared value:** a value two services must agree on is defined once and checked
  (`test_deploy_config.py`); a rule Python and TypeScript both hold is kept in both and checked (`test_ts_sync.py`).
  Add a new pair to those tests.
- **Production practice, not demo code:** write and design as experienced teams do in production, sized to this
  project's target load (README "Target load"; until it states one, ask the user) rather than the largest
  company's. For a design choice or a familiar pattern (SQL, migrations, retries, auth, deploys), say in one line what
  that common practice is; where this repo does otherwise, say why (a Ruling, the load, a `shortcut:` comment naming its limit and when to upgrade). Reviews check the same
  thing. Where common practice and a Ruling here disagree, the Ruling stands, or ask the user.
- **Installed skills** (ponytail, tdd, karpathy-guidelines, codebase-design, ...; `.claude/settings.json` offers
  their plugins to a fresh clone) apply where this file is silent; where they differ, this file wins. The deliberate
  duplications above and the Rulings below are decisions, not findings (a test fake is a second adapter, so a port
  with one real implementation can be a real seam); proof is a failing test in the suite, never an assert in
  production code.

### Rulings

- 2026-11-03: `/v1/me`'s `is_platform_admin and platform_api_enabled` is response shaping (what this API instance
  offers, invariant 11); it stays in the route.
- 2026-11-03: service tests assert through the ports; a read-only port method that exists only for tests is fine
  (`FileRepo.fetch_outbox`).
- 2026-11-03: `UploadService.access` / `_require` stay as pass-through test hooks (race tests patch them).
- 2026-11-03: `IndexAdmin` has one real implementation; it stays a port because tests use a fake in its place.
- 2026-11-03: the upload queue (`packages/shared/src/upload/`) stays in `shared` though only `apps/web` uses it:
  it's framework-free and app-neutral (server and transport behind interfaces), tested, and a candidate for the
  admin console; moving it would be churn.
- 2026-11-03: **folder structure.** The core stays flat by layer (the Layout section and `test_layers.py` carry the
  structure). Features that extend an existing area (share links, groups, a reranker, retention, PII detection, API
  keys, metering) become modules in it. A new area with its own models, external systems and jobs (connectors,
  webhooks, SCIM) becomes its own subpackage (`giodat/<area>/` with service, ports, adapters inside), created as
  its own commit before the feature. Areas depend on the core, never the reverse, and talk to each other only through
  public service methods or events; extend `test_layers.py` to enforce it.

## Security audits

**Every commit** is checked against the classes its diff touches (a route: 2 and 3; a query: 7; uploads: 5 and 8;
a container, chart or compose service: 13 and 14; a new message or consumer: 16; ...), named on its "Verified:"
line. **A full audit** (every class, the whole repo, the dependency scan) runs
before a release, periodically, and when a lock file changes (`/security-audit`, `.claude/skills/`).

Every security review or audit covers these classes explicitly, one by one, and reports "checked, nothing found"
for a clean class so coverage is visible (past audits and their findings: `docs/STATUS.md`):

1. **Path traversal:** storage keys (built from validated ids only), filenames (display-only), API paths the
   web apps build from browser input (`buildUrl` refuses dot segments; still `encodeURIComponent` every id),
   the download proxy (`files-proxy` serves only the clean bucket).
2. **Access control:** tenant check first on every file route, roles (404 vs 403, invariant 8), shares and
   email lookups within the tenant, admin / platform scoping (invariant 11), search filters (invariants 3, 4).
3. **Authentication:** pinned JWT algorithms and required claims (`auth.py`), `email_verified`
   (`JWT_REQUIRE_EMAIL_VERIFIED`), dev switches that need two settings (`ALLOW_DEV_LOGIN` +
   `DEV_LOGIN_IN_PRODUCTION_BUILD`; `AUTH_MODE=dev-headers` + `ALLOW_INSECURE_DEV_HEADERS`), sessions (invariants 12, 15).
   CSRF: the API takes bearer tokens only (no cookies); the web apps change data only through server actions,
   whose `Origin` Next.js checks.
4. **SSRF:** every server-side request goes to a configured URL; no user value may reach a host or path prefix
   (no Next image optimizer, DOCX parsing doesn't resolve entities, parsing has no network).
5. **File upload:** pinned size/type/key in the presigned upload, re-hash + content sniffing + zip limits before
   scanning, ClamAV fails closed, parsing in the `extractor` sandbox (invariant 7), downloads as attachments.
6. **OS command injection:** no shell anywhere; subprocesses get fixed argument lists and no user strings.
7. **SQL injection:** every value is a bound parameter (`%s`). psycopg only accepts literal SQL and ty checks it
   (`make typecheck`): a query with user input in its text fails the build. The escape hatches are `_q()` in
   `postgres.py` (dynamic SQL from code constants and allowlisted column names: `_UPDATABLE`, `_TENANT_UPDATABLE`,
   `_ACCOUNT_UPDATABLE`) and `_file_sql()` in `migrate.py` (the repo's migration files): review every call of
   both. A function with the owner's rights (`SECURITY DEFINER`) runs in a session the caller controls: it pins
   `search_path = public, pg_temp` and every session setting it reads (`timezone`, `lock_timeout`,
   `extra_float_digits`) in its definition, schema-qualifies what it touches, creates no temp tables, and has a test
   calling it as the app role from a hostile session (`test_migrate.py`; migrations 026, 027). ILIKE patterns escape `\`, `%`, `_`.
   Relatives: Elasticsearch gets JSON built with `json.dumps` (`multi_match`, never `query_string`), Redis gets keys
   and numbers as script arguments, not script text.
8. **Resource exhaustion and quota bypass:** size, page and chunk limits (the page limit `max_pages`, 2,000; highlight
   `max_analyzed_offset`), zip limits, sandbox rlimits, rate limits, time budgets (invariant 2); nothing dead or
   rejected escapes the quota while still holding storage.
9. **Data deletion and retention:** deleting a file or a version removes its bytes in every bucket, its index
   chunks and its artifact; failed versions are purged; the quarantine expires (`quarantine-lifecycle.json`);
   retention jobs (audit, outbox, versions) actually run.
10. **Rendering untrusted content (XSS):** filenames, search highlights and LLM answers are rendered as text, never
    HTML (React text nodes, `Highlight`); downloads come from the separate origin as attachments.
11. **Prompt injection and LLM data exposure:** document text is fenced (`prompting.py`), citations validated
    (`ask.py`), only chunks the user can see reach the prompt (`retrieve()`), and the model gets no tools.
12. **Secrets, error exposure and failing safe:** tokens, keys and presigned URLs never appear in logs, error
    responses or trace spans; failures answer generic messages (`/readyz` has no error text, unhandled errors are 500
    "internal"). A setting that is or holds a secret is `field(repr=False)` in `Settings`, so printing the settings
    never shows it. Every error path either fails closed (security checks, data-returning reads: invariant 10, ClamAV)
    or degrades visibly (counted, logged, reported in `/readyz`), and never fails open by accident (a caught
    exception that skips a check, a default that allows).
13. **Misconfiguration and hardening:** containers non-root with seccomp `RuntimeDefault`, no privilege escalation,
    capabilities dropped; NetworkPolicies where a pod mustn't be reached (the extractor, Kafka's filer port, Jaeger);
    only intended ports published (`/metrics`, the Jaeger UI, OpenBao and the tfstate bucket on `127.0.0.1` or
    internal only); storage CORS and the web apps' CSP as narrow as they work; no dev default (keys, passwords,
    `ALLOW_*` switches, `API_DOCS_ENABLED`) reachable in a production build; a chart's or image's defaults read, not
    trusted (its RBAC, its security context).
14. **Software supply chain:** images pinned by version or digest (no `latest`, `stable` or bare major tags), CI
    actions pinned by commit SHA, locks hashed (`uv.lock`, `package-lock.json`, `adapter/requirements.txt`) and
    installed frozen, downloads in images and the CI runner checked against a published checksum, Renovate covering
    each of them, CI jobs only on the isolated runner (`deploy/ci-runner`). The dependency scan below belongs here.
15. **Cryptography:** TLS wherever the network isn't trusted (the kind lab's Elasticsearch, Kafka, OpenBao, the
    tfstate bucket; compose's plain links are dev only: say so); what sits at rest unencrypted, stated (SeaweedFS has
    no server-side encryption); randomness from `secrets` / Web Crypto, never `random`; keys and lifetimes (JWT
    algorithms and expiry, presigned URL expiry, the OIDC refresh store's AES-GCM sealing and HMAC keys); no home-made
    cryptography.
16. **Integrity of code and data:** who may write each Kafka topic (`kafka/access.json` ACLs) and each bucket
    (`seaweedfs/s3.json`), consumers validating a message's shape before acting on it, no unsafe deserialization
    (JSON only: no pickle, no YAML `load`), migration checksums, uploads re-hashed (5), artifacts and indexed chunks
    traceable to a scanned version.
17. **Security logging and alerting:** security events are recorded (the audit log: downloads, searches, asks, admin
    and sharing actions; failed authentication and IP-guard trips as metrics) and the ones that signal an attack are
    alerted on (a burst of 401/403/429, the IP guard cutting off, dead letters), not only operational failures; logs
    and audit rows carry the trace id, so an incident can be followed across services.

**Dependency scan** (with every audit, and whenever `uv.lock`, `package-lock.json` or
`adapter/requirements.txt` changes; results go to `docs/STATUS.md`):
`uvx pip-audit -r <(uv export --frozen --no-dev --no-emit-project --format requirements-txt) --no-deps --disable-pip`,
the same for `adapter/requirements.txt`, and `npm audit --omit=dev`.

**How to run an audit:** start with a design pass (OWASP A06, insecure design): walk the threat model (tenant isolation,
the hostile-upload path, the tenant/operator split of invariant 11, what each deployable's credentials reach) and
check the invariants still hold for what changed since the last audit; then the classes one by one. Reproduce a
finding where it's cheap (a scratch index, a crafted request) and verify the
fix the same way; rank findings by who can trigger them (anyone, any signed-in user, an admin, only a compromised
service) and what they cost (another tenant's data, availability, money). Report each finding as what it is, the
problem, the fix and the cost of skipping it (the ponytail-audit format), plus one line per class; no cap on the
number of security findings.

## Conventions

- Business errors subclass `DomainError` (a `code`, no HTTP); the API maps types to statuses in
  `api.HTTP_STATUS` (add new types there). Auth/rate-limit/LLM errors are plain exceptions with a `code`,
  formatted by the same handler. Pipeline errors are
  `PermanentError` (mark failed / DLQ, no retry) vs anything else (retried). A new `ReasonCode` needs a message in
  `packages/shared/src/upload/errors.ts` (users read that, not `reason`; `test_ts_sync.py` checks).
- Metrics: add to `giodat/metrics.py` (dependency-free Prometheus registry); label by route
  *template*, never by ids. Every fallback or skipped step counts and logs at warning level (e.g.
  `giodat_search_vector_skipped_total`, `giodat_index_chunks_unembedded_total`, the reconciler's `backlog`).
  Every periodic job (`PeriodicRunner`'s relay, reconciler and housekeeping; the backups) exports when it last
  completed a run, and an alert fires when that is older than its period allows (`HousekeepingNotCompleting`,
  `PostgresBackupStale`): a job that is up but fails every run must not be silent.
- Logs: JSON via `obs.py`; pass structured fields with `extra=log_fields(...)`; trace ids propagate
  through outbox payloads automatically (`obs.stamp`).
- Config: add to `Settings` + `Settings.from_env()` in `config.py`; document in README (its "Configuration
  reference" or the topic's section; `test_docs.py` fails otherwise).
- Heavy client libraries are imported lazily, inside the adapter functions that use them (the layer rules
  themselves: "Layered architecture").
- TypeScript: `npm run typecheck` (tsc, strict) covers app code, `packages/shared` tests (`tsconfig.test.json`) and
  both e2e folders; `npm run lint` is ESLint 10 (type-aware typescript-eslint, Next.js, classic React hook rules,
  jsx-a11y). Untyped input (FormData, JWT claims, postMessage data) goes through `text()` / a type guard, never `String()`.
  `packages/shared` exports state their return types (`explicit-module-boundary-types`: the library's contract); app
  components and pages don't need them. `strict` already rejects untyped parameters, and `any` is banned.
- Types: ty checks `giodat`, `tests`, `adapter` with no ignores. In `giodat/` every parameter and return type
  is annotated (ruff `ANN`; an untyped parameter is unchecked by ty): except FastAPI route handlers (a return
  annotation becomes the response model) and `bootstrap.py`'s return types (whichever adapter is configured).
  Optional collaborators (`audit`, `usage`, `directory`) are typed via `TYPE_CHECKING` imports. Dynamic SQL in `postgres.py` goes through `_q()` (built from constants only); re-reading a record
  a request just wrote uses `UploadService._reload` (404 if deleted meanwhile), not a bare `repo.get(...).x`.
- Where a change is documented: behaviour or config → `README.md`; a design decision and why →
  a new record in `docs/adr/`; something verified or found open → `docs/STATUS.md`; a recovery path → `docs/RUNBOOK.md`.
  A change to what a domain word means (a new status, outcome, role or permission) → check `GLOSSARY.md`; if an
  entry no longer matches, propose the edit to the user and commit it with the change. Never add or change a term
  without the user's agreement. A list there (like End's outcomes) is taken from the code that decides it, not
  from memory.
- **Keep the docs current, every change** (the user, 2026-11-18): before committing, check every doc the change could
  have made stale and fix it in the same commit. Docs are all of these:
  - every Markdown file (`git ls-files '*.md'`): this file, `README.md`, `GLOSSARY.md` (its own rule above), `docs/`
    (STATUS, RUNBOOK, the ADRs, the design review), the folder READMEs (`apps/*`, `apps/web/e2e`, `deploy/*`),
    `deploy/terraform/SETUP.md`, `.claude/skills/*/SKILL.md`;
  - the comments and help text that tell how things work: the `Makefile`'s target comments, the compose files'
    (`docker-compose*.yml`, `deploy/*/docker-compose.yml`, `tests/e2e/**/docker-compose.yml`), the Dockerfiles',
    `apps/*/.env.example`, the scripts' headers (`deploy/**/*.sh`, `deploy/**/*.py`), the Terraform, Kustomize and
    chart files' comments, the CLI's `--help` (`__main__.py`), and the docstrings and comments of the code changed.
  Stale means: a command or step that no longer works, a number, state or version the change moved (a DONE item, a
  count, a default), a "next step" it finished, a sentence it made false. The "Verified:" line names the docs
  checked. ADRs are history: add a new one, don't rewrite old ones (only their Status line and corrections of facts
  they got wrong: `docs/adr/README.md`).
  **Changes to this file (CLAUDE.md) need the user's review and go-ahead** (the user, 2026-11-19): show the diff and
  wait for an explicit yes before committing it, even when the rule above calls for the edit; a CLAUDE.md change
  rides in no commit the user hasn't seen.
- Test names state the behaviour (`test_a_file_that_fails_every_time_ends_failed_even_during_a_backlog`), so a
  failure explains itself.
- Commit messages say what changed, why, and a "Verified:" line with what actually ran (suites, stack tests, a
  reproduction). When images changed, commit only after the stack tests passed on the rebuilt stack: kind
  (`make kind-up`, `make kind-e2e`), and compose too when the change touches it or its own features.
- **Reviews for code commits, before main** (docs-only commits skip them, but wait for the user: show the diff and
  commit only after their yes): code changes are committed on a branch (`git switch -c <topic>`), never on main. Run
  `ponytail-review` on the uncommitted change and fix or answer its findings before committing; after committing, run
  `mattpocock-skills:code-review` against main (CLAUDE.md is the standard; the spec is the request or its STATUS.md
  task). Until it merges, the branch's commit is a draft: fix each finding *in* it (`git commit --amend`; several
  commits: `git reset --soft main`, commit again) and rewrite its message so every claim is true for the code as
  it now is: run again what its "Verified:" line names (amended code isn't verified by an earlier run), then
  review the amended commit the same way, until a `code-review` finds nothing left to fix (judgement calls the user
  chooses to keep count as nothing left). Only then merge it (`git switch main && git merge --ff-only <topic>`):
  main holds reviewed code only. The "Verified:" line lists the reviews that ran and what each one caught.
  **Commit messages are true** (the user, 2026-11-25). A commit on main (or pushed anywhere but `lab`) is never
  rewritten: a message found wrong later is corrected by a new commit that names it and says what was wrong.

## Tests

How to prove a change: "Tests prove the change" under Commands. Where a test goes (these are the agreed seams;
ask before testing at a new kind of seam: a new area or subpackage, an app's first test):

- **Service behaviour** → the `c` fixture: the memory doubles of the external systems and the real `PostgresRepo` (a
  temporary database migrated with the real tool, emptied for each test). Every test that uses a repository needs
  Postgres: `TEST_DATABASE_URL` (see Commands), else local binaries or testcontainers; without any, those tests skip,
  and CI (`GIODAT_REQUIRE_POSTGRES=1`) fails instead. Assert through the service's public methods where they show the
  result; through the port (`c.repo`) when the effect is only visible there (outbox messages, quota, statuses no
  service method returns).
- **Config and structure** → static tests: `test_deploy_config.py` (compose, `s3.json`), `test_layers.py` (imports),
  `test_ts_sync.py` (Python and TypeScript agree), `test_docs.py` (the README documents every setting; the ADR index matches its records). **Stack** → `tests/e2e` (`make e2e`), browser → `make web-e2e` /
  `make admin-e2e`, on kind first (`make kind-e2e`); alerts → `make alerts-test`. `make search-eval` measures quality; it isn't a test.
- **TypeScript:** `packages/shared` holds code that is framework-free (no React/Next) and knows nothing app-specific
  (no app routes, components or server actions), whether one app uses it today or more; it's tested there with
  `tsx --test`. Other logic stays in its app and is tested there (add a `tsx --test` script to the app with its
  first test). When in doubt, ask.
- **Races and time:** deterministic only. Wrap a collaborator so the competing step runs at the right moment (e.g.
  patch `repo.transition`), and inject a clock; never sleep or rely on timing. Patch your own code only to time a
  race or inject a failure, and wrap it (call the real one) rather than replace its behaviour.
- **Stack tests** accept every legitimate ordering of concurrent paths and check the final state. Hybrid search
  always returns the nearest documents, so browser tests check `expectNotInResults`, not "No matches.". Keep the
  full output of a failing run.
- **Judge a run by pytest's exit code and the failing test's name**, not by grepping its output.
- **Coverage floor** (CI): 85% for the Python service (lines + branches; `pyproject.toml`, `pytest --cov`) and for
  `packages/shared` (lines and branches; its `test` script). A smoke alarm, not proof ("Tests prove the change" still
  decides): raise a floor when coverage rises, never lower it without a reason in the commit. The apps have none
  (Playwright covers them).
- `test_migrate.py` covers the migration tool and upgrading a database with data (005's move).
