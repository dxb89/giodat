# Giodat: file upload → ingestion pipeline → hybrid search

A multi-tenant document search service: direct-to-storage uploads, verified completion with a transactional outbox, scan → extract → index workers on Kafka, and BM25 + kNN search in Elasticsearch.

When something breaks: [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

## Architecture

```
client ──POST /v1/uploads──► API ──presigned URL──► client ──PUT──► SeaweedFS (uploads-untrusted)
                                                                        │ filer notification
                                                                        ▼
                                              Kafka seaweedfs_filer ─► s3-event-adapter ─► s3-events
                                                                                              │
 complete call ─(queues {"finalize": id} via outbox)──────────────────────────────────────► s3-events
 reconciler ────┐                                                                             ▼
                └──► finalizer worker: HEAD + size + sha256 ─► Postgres (status=uploaded + outbox row, one txn)
                                                                        │ outbox relay
                                                                        ▼
   files.uploaded ─► scan (magic bytes, zip-bomb guard, ClamAV) ─► uploads-clean | uploads-quarantine
   files.scanned  ─► extract (parsing + OCR in the no-network `extractor`, chunking) ─► artifact JSON
   files.extracted─► index (embed + bulk into ES alias `chunks`) ─► status=indexed
   files.deleted  ─► deleter (purge ES docs + all objects; user purge jobs, in batches)
   files.acl      ─► acl worker (rewrite chunk ACLs after share/unshare)
   failures       ─► files.dlq
```

Search and ask (read path, in the API):

```
client ──GET /v1/search?q=…&cursor=…──► API: security filters from the token (tenant, owner/ACL)
                                         │ in parallel (SEARCH_PARALLELISM pool):
                                         ├─► ES keyword (BM25, best chunk per file) ─┐
                                         ├─► embed query ─► ES kNN (pre-filtered) ───┼─► RRF fusion (250 chunks)
                                         └─► ES facets (type, owner) ─────────────┐  │
                                                                                  ▼  ▼
                                   Postgres: still visible? current version? (one query; ES may lag)
                                                                                  │
                                    best chunk per file ─► page slice + next_cursor, facet counts ─► audit ─► client

client ──POST /v1/ask──► API: same retrieval + access check ─► fenced sources ─► LLM ─► citations validated ─► audit ─► client
```

`POST /complete` never reads the object: it finalizes multipart if needed, does a `HEAD`, queues a finalize request and returns `202` with `"verification": "queued"`. Retrying it is safe: if the parts were already assembled, it just queues verification again. The finalizer worker verifies size and SHA-256. With `S3_SIGN_CHECKSUM=true` (AWS S3) the store rejects bad bytes on `PUT` and stores the checksum, so verification is a single `HEAD`. Otherwise (SeaweedFS), the worker streams and hashes the object.

Every stage is idempotent: it checks the record's status, does its work, and advances with a conditional `UPDATE ... WHERE status = ANY(...)`. Redelivered messages are no-ops.

## Layout

The full map, with the rules for each part, is in `CLAUDE.md` ("Layout", "Layered architecture").

| Path | What |
|---|---|
| `giodat/api.py`, `giodat/__main__.py` | the HTTP API (OpenAPI at `/docs` when enabled) and the CLI (api, workers, reindex, migrate, admin, ...) |
| `giodat/bootstrap.py` | wires services to adapters (`Container`; memory adapters for tests) |
| `giodat/uploads.py`, `access.py`, `sharing.py` | files and versions (upload, complete, cancel, download, restore, delete), the access policy, sharing |
| `giodat/finalizer.py`, `pipeline.py`, `worker.py` | verification, reconciler, outbox relay, housekeeping; the scan / extract / index / delete stages; the worker loop with retries and the dead-letter queue |
| `giodat/search.py`, `ask.py`, `reindex.py` | hybrid search (RRF, facets, access re-check), answers with citations, rebuilding the index |
| `giodat/identity.py`, `auth.py`, `ratelimit.py`, `audit.py`, `admin.py`, `usage.py` | tenants and users, tokens, rate limits, the audit log, admin actions, daily usage |
| `giodat/ports.py`, `giodat/adapters/` | the interfaces, and their implementations: Postgres, S3, Kafka, Elasticsearch, ClamAV, Redis, the extraction sandbox, embeddings, LLMs, in-memory fakes |
| `giodat/domain.py`, `messages.py`, `prompting.py`, `config.py` | models and validation, event shapes, LLM prompts, settings |
| `migrations/` | versioned schema migrations, applied by `python -m giodat migrate` (compose's `migrate` service runs it first) |
| `tests/unit`, `tests/integration` | service tests on the real Postgres repository with memory doubles of the other external systems (ADR 65; a database is needed, see "Tests"), plus static checks of compose, the kind overlay, layering and Python/TypeScript agreement |
| `tests/e2e` | against the compose stack; `search_quality.py` is `make search-eval`, `load_ingest.py` is `make load-ingest`, `load_probe.py` is `make load-probe`, `oidc_refresh/` is `make oidc-refresh-check` |
| `packages/shared` | TypeScript shared by the web apps: API client, formatting, types, the upload engine, sign-in helpers (dev tokens, OIDC refresh) |
| `apps/web` | end-user Next.js app (http://localhost:3001) |
| `apps/admin-web` | admin console, deployed twice: tenant console (http://localhost:3000) and operator console (http://localhost:3002) |
| `adapter/`, `files-proxy/`, `pgbouncer/`, `seaweedfs/`, `es/`, `observability/`, `deploy/` | storage events → S3-style events, the download origin, the connection pooler's config, storage identities and lifecycle rules, the index mapping, Prometheus config and alerts, an example edge proxy, the Kubernetes practice lab and dev stack (`deploy/k8s`: the Kustomize manifests; `deploy/terraform`: kind, Terraform for the platform, Argo CD for the app; its `SETUP.md` sets it up on a new machine) |
| `docs/` | `adr/` (why), `RUNBOOK.md` (outages), `STATUS.md` (verified, open), the design review |

## Run

Two stacks, one at a time (the dev machine can't hold both: stop one before starting the other).

### Develop: the kind dev stack

Closest to production (TLS at the edge, operators for the data services, a secret manager, network policies,
monitoring and logs, GitOps through Argo CD), and the stack changes are verified on first. Setting it up on a machine,
once: [`deploy/terraform/SETUP.md`](deploy/terraform/SETUP.md). Then, every time:

```bash
AUTO_APPROVE=1 make kind-up          # deploy this tree (committed or not): build, push, Terraform, Argo CD syncs it
make kind-e2e                        # the API, web app and admin console suites, through port-forwards
```

The web apps are reached through port-forwards (their origins are built in as localhost; SETUP.md "Daily use"):
http://localhost:3001 the user app (dev login), http://localhost:3000 the tenant console, http://localhost:3002 the
operator console. The API also answers at the edge, HTTPS with the lab's CA: `https://api.giodat.test:8088`. After a
reboot: SETUP.md "Daily use". How the lab is built and what each part does: `deploy/terraform/README.md`.

Commands in this README that start with `docker compose` are compose's. On kind, the same `python -m giodat ...`
runs in a pod: `kubectl -n giodat exec deploy/api -- python -m giodat ...`.

### Try it in one command: compose

No Terraform, secret manager or GitOps: the whole stack in containers, for a first look, compose's own features (the
OIDC mock below, `make load-ingest`, CI's `e2e.yml`) and before a release.

```bash
make up                             # generates lock files if missing, then docker compose up --build
                                    # (locks are committed, so `docker compose up -d --build` works too;
                                    # prefix either with sudo if your user can't reach Docker)
                                    # first start: ClamAV needs a few minutes to load signatures
curl localhost:8000/healthz
open http://localhost:3001          # user app: dev login, upload, search, ask
```

### Migrations

The schema lives in `migrations/NNN_name.sql`, and `python -m giodat migrate` applies it. In compose, the one-shot `migrate` service runs first and everything else waits for it.

- **One transaction per file:** a migration applies completely or not at all. Each is recorded in `schema_migrations` with a checksum.
- **Safe to start many at once:** an advisory lock makes concurrent runs queue rather than collide, and a second one,
  taken in the server's `postgres` database, queues the migrations of different databases on one server (they share
  roles). Each lock waits up to `lock_timeout` (60 s), so a run can wait twice that before it gives up with an error.
  Where the migrate login can't connect to `postgres` (some managed services), it logs a warning and runs on its own
  database's lock.
- **Short waits for a busy table:** while a migration waits for a table's lock (a long query or transaction holds it),
  Postgres queues every later query on that table behind it. So a migration waits at most 5 s, then lets go (the queue
  moves on) and tries again a second later, 20 times (about 2 minutes) before the run fails with "stayed busy"; run it
  again once the long query is done. A `-- migrate: no-transaction` migration (`CREATE INDEX CONCURRENTLY`, which
  blocks no query while it waits) keeps the 60 s wait and isn't retried: cut short, it would leave an invalid index.
- **Applied migrations can't be edited:** the checksum check refuses it. Add a new file instead.
- **No transaction when you need it:** `-- migrate: no-transaction` as the first line, for `CREATE INDEX CONCURRENTLY`. Not yet safe with several `migrate` runs at once: a run waiting for the lock and a concurrent index build deadlock (`docs/STATUS.md`); until the runner waits differently, build indexes on small tables in a transaction, and run a concurrent build only from a single `migrate`.
- **`--status` / `--check`:** list the state, or exit 1 if anything is pending (use it as a deploy gate).
- **Deploy order:** migrate, then roll out code. So migrations must work with the release that's already running (add columns now, drop old ones in a later release).
- **Databases created by the old setup** (schema applied by Postgres initdb): adopt them once with `docker compose run --rm migrate python -m giodat migrate --baseline 7`, or recreate with `docker compose down -v`.

### Releasing

A release is an annotated git tag on `main`, `vYYYY.MM.N` (CalVer: the year, the month, and that month's next
number from 0), and its notes in `CHANGELOG.md`: one line per commit since the previous release, newest first.

```bash
make release        # on main, clean and pushed: writes CHANGELOG.md, commits "Release vX", tags it (locally)
git show v2026.11.0 # read it
git push origin main v2026.11.0   # what makes it a release: the push (whoever releases does it, after reading)
```

`make release` refuses off `main`, with uncommitted changes, with `main` not matching Gitea's, or with nothing new.
Before tagging, the checks a release needs: the stack tests on kind and on compose (CLAUDE.md), the security audit
and the dependency scan (`/security-audit`), `make kind-upgrade-drill` (from the previous release, its default).
Deploying a release means deploying its tag; a release is out once every deployment runs it (what ADR 70's steps
wait for). Rolling back: the previous tag's images under the current infrastructure, docs/RUNBOOK.md "Rolling back a
release". The first release's notes list every commit since the project began.

### Credentials per service

Each service gets only what it needs, so a compromised one (the extract worker opens hostile files) can't reach the rest:

- **Postgres:** three logins, each for one job. `python -m giodat db-roles` runs first, as a superuser (the only thing that uses one; compose: `init-db-roles`, kind: the `migrate` Job's init container): it creates the schema owner `giodat_owner`, the `giodat_app` role and the services' login `giodat` in it with its statement timeout (`DB_STATEMENT_TIMEOUT_MS`: the services reach Postgres through PgBouncer, `pgbouncer/` in compose, which refuses a per-connection timeout), and hands everything in schema `public` to the owner. Idempotent; a password is set only when its login is created (`DB_OWNER_PASSWORD`, `DB_APP_PASSWORD`). Then `migrate` runs as `giodat_owner`, which owns the schema and is no superuser: a hole in one of its `SECURITY DEFINER` functions stays inside the schema (no `COPY ... PROGRAM`, no server files). It may create roles (migration 008 makes the old `searchsvc_app`, 012 drops it again): in Postgres 16 that can't make a superuser or alter roles others made. Everything else connects as `giodat`: rows only, no DDL, no `TRUNCATE`, no edits to the migration history or the audit log. In production, run `db-roles` with your DBA's superuser and the secret store's passwords, or create the same roles yourself (`giodat/db_roles.py` lists them).
- **Storage:** one key per service, scoped to its buckets (`seaweedfs/s3.json`; on AWS, one IAM policy each). The extract worker reads the clean bucket and writes extracted text to the artifacts bucket (ADR 70, 71; its key keeps a write to the clean bucket, which its code no longer uses, until the move's last step takes it away). Relay, retrier and acl get no key. The `devkey` Admin identity is for `init-buckets` only.
- **Extraction:** the files are parsed in the `extractor` container: no network (`network_mode: none`), no environment, read-only, no capabilities. `worker-extract` (which has the storage key) only passes bytes over a Unix socket on a shared volume.
- **API only:** the token secret (`JWT_SECRET`), `ANTHROPIC_API_KEY` and the API's storage key (`x-api-env` in compose).

`tests/unit/test_deploy_config.py` checks the compose file and `s3.json` against this.

### Reproducible builds

Builds install exact, hashed versions from lock files:

- `uv.lock` (from `pyproject.toml`)
- `package-lock.json` (npm workspaces)
- `adapter/requirements.txt` (from `requirements.in`)

`make lock` creates or refreshes them using the uv and node container images, so nothing needs installing locally. Commit the results.

- **CI** (`.github/workflows/ci.yml`) fails if a lock is missing or out of date, once it runs: no runner does yet
  (`docs/STATUS.md`, "The isolated CI runner"); until then the local run and the pre-push hook are the gate.
- **Renovate** (`renovate.json`) is configured to propose weekly grouped updates, refresh the locks, and pin Docker
  images and GitHub Actions to digests, but no bot runs it yet (STATUS): the dependency scan is run by hand.

## API

Interactive docs: http://localhost:8000/docs (compose sets `API_DOCS_ENABLED=true`; they're off by default, so production serves no `/docs`, `/redoc` or `/openapi.json`).

Request bodies are JSON only (file bytes go to storage directly) and at most 1 MiB: a larger body gets `413 request_too_large` before the API reads it, so a front proxy's limit is a second line, not the only one.

### Health and readiness

| Endpoint | Meaning | Use for |
|---|---|---|
| `GET /healthz` | the process is up; answered on the event loop, so it answers while every worker thread is busy (an overloaded instance stays alive) | liveness probe (restart when failing) |
| `GET /readyz` | this instance can serve traffic; per-dependency status | readiness probe / load balancer health check |

`/readyz` checks Postgres, Elasticsearch, Kafka, object storage and Redis (when it's the rate-limit backend). The checks run in parallel with a timeout (`READY_TIMEOUT_S`, 1 s), and results are cached for `READY_CACHE_S` (2 s) so frequent probes don't load the dependencies.

- **503 only when a required dependency is down.** `READY_REQUIRED` defaults to `postgres`, because nothing works without it.
- **Other failures give 200 with `"status": "degraded"`**, so the instance stays in rotation. Elasticsearch, Kafka, storage and Redis are shared by every instance. If they made instances unready, an Elasticsearch outage would take down uploads and downloads too, instead of only search.
- The response has names, `ok`, `required` and timings only. Error details go to the logs, not to callers.
- The `giodat_dependency_up{dependency}` metric tracks each dependency.

### Auth

`AUTH_MODE=jwt` (default): every request needs `Authorization: Bearer <JWT>`. The token's signature and `exp` are verified, and `iss` / `aud` against `JWT_ISSUER` / `JWT_AUDIENCE`, and the algorithm is pinned (`none` and HS/RS confusion are rejected). `sub` becomes the user (prefixed with `JWT_SUBJECT_PREFIX`, if set); the `tenant_id` claim (`JWT_TENANT_CLAIM`) becomes the tenant.

- **Production:** `JWT_JWKS_URL=https://<your-idp>/.well-known/jwks.json` with `JWT_ALGORITHMS=RS256`, plus `JWT_ISSUER` and `JWT_AUDIENCE` (required with a JWKS URL: an IdP's keys can sign for many issuers and apps, e.g. Microsoft Entra's common keys sign every Entra tenant's tokens, so the service refuses to start without both). Keys are cached and re-fetched on rotation.
- **Compose:** HS256 with a dev secret. Mint a token with:

```bash
TOKEN=$(docker compose exec -T api python -m giodat token --user alice --tenant acme)
```

- **Email:** a token's `email` is used only with `email_verified: true` (sharing finds people by email, so an unverified address could receive files meant for someone else). If your IdP doesn't send the claim at all (e.g. Microsoft Entra ID), set `JWT_REQUIRE_EMAIL_VERIFIED=false`; an explicit `email_verified: false` is never trusted.

`AUTH_MODE=dev-headers` trusts `X-User-Id` / `X-Tenant-Id` from anyone and exists only for local experiments: it also needs `ALLOW_INSECURE_DEV_HEADERS=true`, or the service refuses to start.

**Trying SSO locally:** an opt-in overlay adds a mock OIDC provider ([mock-oauth2-server](https://github.com/navikt/mock-oauth2-server)) and switches the API and both web apps to it:

```bash
docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d --build
```

- "Sign in with single sign-on" shows the provider's login form. The username becomes the user id (letters, digits, `-`, `_`). Every user is in tenant `acme`. For the tenant console, put `{"roles": ["tenant_admin"]}` in the form's claims box.
- The operator console (:3002) and `api-internal` use a second issuer on the same provider (`/staff`), standing in for your company IdP. Its tokens carry tenant `platform` and the `platform_admin` role. `api-internal` accepts only that issuer, so customer tokens are refused there, and prefixes staff user ids with `staff-` (`JWT_SUBJECT_PREFIX`), so the same username on both issuers is two separate users.
- Access tokens live 2 minutes (`oidc/config.json`), so you can watch the apps refresh them.
- In this mode the API only accepts the provider's tokens: dev login and the e2e suites need the plain stack again (`docker compose up -d`).

### Tenants and users

There are three tables: `tenants`, `users` and `file_shares` (`migrations/003_*`). The IdP stays the source of truth for credentials, so there's no signup flow.

- **Just-in-time provisioning:** the first valid token for an unknown tenant or user creates the row. `email` and `name` claims keep the profile in sync.
- **Enforcement:** suspended tenants and deactivated users get `403` while their token is still valid. Lookups are cached per process for `IDENTITY_CACHE_TTL_S` (30 s). A change made through the API or the `admin` CLI is broadcast over Redis (`RATE_LIMIT_BACKEND=redis`), so every API process applies it at once; without Redis, or while it's down, and for changes made straight in the database, it takes effect within that window.
- **Per tenant:** `quota_bytes` (atomic quota check) and `rate_multiplier`, which scales every rate limit for that tenant's plan.
- `GET /v1/me` returns the user, plan, quota and usage.

Admin CLI (run inside any app container, e.g. `docker compose exec api ...`):

```bash
python -m giodat admin tenant-update acme --quota-gb 50 --plan pro --rate-multiplier 5
python -m giodat admin tenant-suspend acme        # / tenant-activate
python -m giodat admin user-deactivate <user_id>  # / user-activate
python -m giodat admin user-purge <user_id>       # deactivate now; the deleter worker deletes owned files + revokes received shares
python -m giodat admin dlq-replay [--dry-run]     # send dead letters back to their stages (docs/RUNBOOK.md)
python -m giodat admin move-artifacts [--dry-run] # once (ADR 70, 71): old artifacts out of the clean bucket (RUNBOOK)
python -m giodat admin sweep-orphans [--delete]   # storage objects no live version backs: report, or delete
```

### Versions

Each file has a history. `files` holds identity (owner, ACL, `current_version`); `file_versions` holds each upload's bytes and pipeline status.

| Route | Who | What |
|---|---|---|
| `POST /v1/files/{id}/versions` (+ `If-Match: <latest>`, `Idempotency-Key`) | owner, editor | upload a new version (same body/flow as a new upload, optional `comment`) |
| `GET /v1/files/{id}/versions` | owner, editor | history: who, when, comment, status, which is current |
| `GET /v1/files/{id}/download?version=N` | owner, editor (viewers: current only) | download a specific version |
| `POST /v1/files/{id}/versions/{v}/restore` | owner, editor | make an old version current again, as a new version |
| `DELETE /v1/files/{id}/versions/{v}` | owner | delete one non-current version |

How versions behave:

- **Swap only on success.** `current_version` advances only when a version reaches `indexed`, in the same transaction. Until then, search, ask and downloads keep serving the previous version. A rejected or failed upload never replaces a good one.
- **Newer always wins.** The pointer only moves forward, so a late v2 can't override v3. Older versions' chunks are removed from the index after each swap, and search also drops chunks of non-current versions during the swap window.
- **No lost updates.** If `If-Match` doesn't name the latest version, the response is 409 `version_conflict`. Identical bytes return the current version unchanged.
- **Cheap restores.** A restore copies the version's bytes and stored chunks server-side and goes straight to indexing, with no rescan or re-extraction.
- **Quota and version retention.** Every kept version counts against the tenant quota. Housekeeping prunes indexed, non-current versions beyond the tenant's `keep_versions` (default 20; `admin tenant-update --keep-versions N`).

### Sharing

| Route | Who | What |
|---|---|---|
| `POST /v1/files/{id}/shares` `{"email": "bob@acme.com", "role": "viewer"\|"editor"}` | owner | share (or change the role) with a user **in the same tenant** who has signed in at least once |
| `GET /v1/files/{id}/shares` | owner | list recipients |
| `DELETE /v1/files/{id}/shares/{user_id}` | owner | revoke |

- **What recipients can do:**
  - **Viewers:** see the file in search and ask (with `owner_name`, `shared: true`), check its status, and download the current version.
  - **Editors:** additionally upload new versions, restore old ones, see the history and activity, and download any version.
  - **Owner only:** deleting the file or a version, and managing shares.
- **Error codes:** people who can see a file but lack the permission get `403`; everyone else gets `404`.
- **How it propagates:** a share is written to `file_shares` and `files.acl`, and a `files.acl` event goes out in the same transaction. The acl worker then rewrites the ACL on every Elasticsearch chunk.
- **Ordering:** the event carries only the file id, and the worker always applies the *current* ACL. Out-of-order events can't resurrect a revoked share.

### Downloads

Download URLs are signed for a **separate origin** (`S3_DOWNLOAD_ENDPOINT`; `files-proxy` on `:8334` in compose) and force `Content-Disposition: attachment` plus a safe `Content-Type` (markdown and text are served as `text/plain`). The proxy also sets:

- `X-Content-Type-Options: nosniff`
- `Content-Security-Policy: default-src 'none'; sandbox`
- `Referrer-Policy: no-referrer`
- forces `attachment` even if the store ignored the override
- serves only the clean bucket, and only `GET`/`HEAD`

An uploaded HTML, SVG or script file therefore can't render or run in your app's origin. In production, use a **separate registrable domain** (e.g. `files.example-usercontent.com`, not a subdomain of your app), so browsers never send it your app's cookies. A CDN in front of the clean bucket with a response-headers policy does the same job as `files-proxy`.

### Search filters and facets

`GET /v1/search` accepts:

- `types=pdf,docx,text,markdown`
- `scope=all|mine|shared`
- `owner=<user_id>`
- `after=YYYY-MM-DD` / `before=YYYY-MM-DD` (upload date)

With `facets=true`, the response adds per-type and per-owner counts of matching **files** (not chunks). Each facet ignores its own selection, so the UI can still offer the other options. Counts come from keyword matches and are **access-checked like the results**: each facet bucket returns its file ids (up to `FACET_FILES_PER_BUCKET`, 200), and only files Postgres says the user can still see are counted. So deletions and revoked shares are reflected before the index catches up. When a bucket has more files than that, the count is scaled from the sample and marked `"approximate": true`; the web app shows it as `~N`.

**Pages:** each response has `next_cursor` (null on the last page); pass it back as `cursor` with the same `q`, `k`, `mode` and filters for the next page. A cursor from a different search is refused with 400. Every page fuses the same 250 chunks (`SEARCH_WINDOW` = 5 × the largest `k`) and slices them, because RRF rankings shift with depth: that keeps pages of one search from repeating or skipping results, and caps a search at the files those 250 chunks cover. Pages are access-checked like the first one. Files indexed or deleted between two requests can still move results across a page boundary.

The slow steps of one search run in parallel on a bounded pool (`SEARCH_PARALLELISM`, 16): the keyword query, embedding the query followed by the vector query, and the two facet queries. Latency is roughly the slowest of these, not their sum.

### Ask your documents

`POST /v1/ask {"question": "...", "types"?, "scope"?, "owner"?, "after"?, "before"?}` returns `{answer, citations[{n, file_id, filename, page, version, snippet}], grounded, model}`.

- **Retrieval:** reuses search (hybrid ranking, the Postgres access check, current versions only), so answers can only draw on documents the asker may see. It takes at most 3 chunks per file and stays within `ASK_MAX_CHUNKS` / `ASK_MAX_CONTEXT_CHARS`.
- **Document text is untrusted:**
  - It's fenced in `<source>` blocks, and anything that could close a block is neutralised.
  - The model is told never to follow instructions inside sources.
  - Citations pointing at sources that weren't sent are stripped.
  - `answer` is plain text: render it as text, never as HTML. The model is asked for plain text, and the Markdown it
    writes anyway is removed (`**bold**`, `#` headings, backticks; `*` bullets become `- `). A degraded answer quotes
    the documents as written.
- **Backends:** `LLM_BACKEND=anthropic` (Claude via the Messages API; set `ANTHROPIC_API_KEY`, optionally `ANTHROPIC_MODEL`), `ollama` (a local model, below), or `extractive` (default without a key; quotes the best-matching source sentences with citations, no LLM).
- **A local model** (`docker-compose.ollama.yml`, opt-in): Ollama in its own container, on a network only the two
  APIs join, with no route out. Pull the model on the host once (`ollama pull ministral-3:3b`; resumable), copy it
  into the container's volume (`make ollama-seed`, only that model's files), then start the stack with
  `docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d`. A small model on a CPU answers one
  question at a time, so the overlay sets `ASK_MAX_CONCURRENT=1` (the next asker gets `503` busy with `Retry-After`
  at once), `ASK_MAX_CHUNKS=3` (a shorter prompt) and an `LLM_TIMEOUT_S` measured on this machine. The user app's `ASK_TIMEOUT_MS`
  (default 45 s) must stay above `LLM_TIMEOUT_S`, or a slow answer ends as a web-side timeout: the overlay sets 120 s
  (`test_deploy_config.py` checks the order).
- **Cost control:** its own rate-limit group (`ask`: 10/min per user, 300/min per tenant by default). When the model is busy (every slot taken) or unavailable (overloaded, down, too slow), ask still answers: it quotes the most relevant passages with their citations, marked `"degraded": "busy"` or `"unavailable"` (counted as `giodat_ask_requests_total{outcome="fallback_..."}`, logged as a warning). Only without a fallback (the extractive backend itself) would that be `503 llm_unavailable` with `Retry-After: 2`. At most `ASK_MAX_CONCURRENT` LLM calls run per API process (default: a quarter of `API_THREADS`, at most 16, so 16 with the default 64 threads); beyond that, ask answers at once by quoting the passages (degraded "busy", above; a `503` only without a fallback). Each call holds an API thread for up to `LLM_TIMEOUT_S` (30 s), so without the cap a slow LLM would take every thread (`API_THREADS`, 64) and stall uploads, search and downloads. Set explicitly, it must stay below `API_THREADS` (checked at startup). Metrics: `giodat_ask_requests_total`, `giodat_llm_duration_seconds`, `giodat_llm_tokens_total`.

### Audit log

`audit_events` is append-only (a trigger blocks `UPDATE`; only the retention job deletes, after `AUDIT_RETENTION_S`, default ~13 months). Postgres keeps every row for at least 365 days whatever the app asks (ADR 64): the purge and the month drop run only through owner-defined functions that refuse a younger cutoff, and an `AUDIT_RETENTION_S` under 365 days is refused at start. It is partitioned by calendar month (UTC): retention drops whole months past the cutoff and deletes only the rest row by row; housekeeping keeps this month and the next two ready, and a `DEFAULT` partition takes any row whose month isn't there yet (moved into its month when that is made), so the audit write never fails for a missing month. Each event has an actor, action, file, details, the request's `trace_id`, and a timestamp.

- **Recorded:** uploads and new versions, cancels, restores, downloads, version and file deletes, share grants and revocations, searches and questions (`AUDIT_RECORD_SEARCHES=false` to stop), admin actions (from the consoles: the admin, `platform:<id>` for an operator; from the CLI: actor `system`), user purges, billing adjustments and exports, and the orphan sweep (actor `system`).
- **`GET /v1/audit`** (filters: `file_id`, `actor` (a user id, `platform:<id>` for an operator, or `system`), `action`, `since`, `until`; cursor-paginated) needs the tenant admin role: `"roles": ["tenant_admin"]` in the token (`JWT_ADMIN_ROLE`).
- **`GET /v1/files/{id}/activity`** shows one file's events to its owner and editors.
- **Write policy:** downloads, searches, questions and billing exports **fail closed**: no audit row, no data. Sharing, admin actions and billing adjustments commit **with** their audit row or not at all (the row is written in the change's transaction; ADR 68). File uploads, versions and deletes are recorded after they commit; a failed audit write there is logged and counted (`giodat_audit_write_errors_total`) rather than reporting a change that did happen as failed.

### Files, batch status, cancel

Endpoints the web app's upload widget and file lists use:

| Route | What |
|---|---|
| `GET /v1/files?scope=mine\|shared\|all&status=processing\|ready\|failed&q=&sort=updated\|name&limit=&cursor=` | latest version of each file you can see; cursor pagination. `ready` = the file has a current version (even while a newer one is processing or was refused); `processing` / `failed` = it has none yet, by its latest version |
| `GET /v1/uploads?ids=a,b,c` | status of up to 100 files in one call: `{"files": [...], "missing": [...]}` |
| `POST /v1/uploads/{id}/cancel` | uploader only, while `pending`. A new file disappears and its quota is released; a pending new version is dropped and the current one stays. Otherwise `409 not_pending` |

**Delays are visible.** Every file response carries `delayed`: `true` while a version has waited in the pipeline (uploaded, scanned or extracted) longer than `STUCK_AFTER_S` since its upload began, during an outage or a long queue. The web app shows "Taking longer than usual: it will continue on its own". An outage never fails a file: it waits and resumes (ADR 23).

**Rejection reasons are machine-readable.** A failed, rejected, expired or deleted version has a `reason_code` next to the human `reason`:

`malware`, `type_mismatch`, `size_mismatch`, `checksum_mismatch`, `too_large`, `archive_rejected`, `part_sizes`, `extraction_failed`, `too_many_pages`, `no_text`, `expired`, `canceled`, `stuck`, `pruned`, `deleted`.

Clients should key on `reason_code`; the wording of `reason` may change.

### Web app

`apps/web` (http://localhost:3001 in compose, and on kind through its port-forward; see its README) is the end-user app: upload, my files, shared with me, file detail (versions, sharing, activity), search with facets, and ask with citations.

- Tokens stay on the Next.js server.
- File bytes go straight from the browser to storage on presigned URLs, so `seaweedfs/cors.json` must allow the app's origin.
- The upload engine (`packages/shared/src/upload`) hashes in a Web Worker, keeps one idempotency key per file across retries, lets the server dedupe by name and hash (a renamed copy is a new file), and uploads multipart parts in parallel with retries.
- Interrupted uploads resume: after a reload, re-adding the same file continues it.
- If the login expires mid-upload, uploads pause and the user signs in again in a popup without leaving the page. SSO tokens are refreshed automatically; set `OIDC_SCOPE` to include `offline_access` if your IdP needs it for refresh tokens.
- Status polling is batched into one call.

### Admin console and admin API

`apps/admin-web` is a Next.js admin console (see its README), deployed twice from one image:

| | Tenant console (`admin-web`, :3000) | Operator console (`operator-web`, :3002) |
|---|---|---|
| For | your customers' tenant admins | your staff |
| Reachable from | the internet | your internal network / VPN only |
| `API_URL` | the public `api` (no platform routes) | `api-internal` (`PLATFORM_API_ENABLED=true`) |
| Sign-in | your customers' SSO | your company IdP (SSO, preferably phishing-resistant MFA), role `platform_admin` from an IdP group |
| Session (from sign-in, however active) | 8 hours | `SESSION_MAX_AGE_S` (compose: 2 hours) |
| Dev login | local stack only | local stack only |

Why two: the tenant console must face the internet, and if it talked to `api-internal`, the cross-tenant routes would be reachable from the internet through it, guarded only by a role claim. In production, configure `api-internal` with **only** your staff IdP (`JWT_JWKS_URL`, `JWT_ISSUER`, `JWT_AUDIENCE`): a customer token is then refused outright, whatever roles it claims. Staff tokens need a tenant claim too (`JWT_TENANT_CLAIM`); add a constant such as `platform`, and make sure no customer tenant can get that id. Set `JWT_SUBJECT_PREFIX=staff-` on `api-internal`: user ids come from each IdP's `sub`, and one id belongs to one tenant, so a staff `sub` equal to a customer's would lock out whoever signs in second. `/v1/me` reports `is_platform_admin` only on an API with the platform routes, so the tenant console never shows the Platform pages.

The API surfaces:

| Routes | Role | What |
|---|---|---|
| `GET /v1/admin/overview`, `/v1/admin/usage?days=`, `/v1/admin/users` | `tenant_admin` | own tenant: plan, quota, counts, daily usage, users (search, paginate) |
| `POST /v1/admin/users/{id}/deactivate\|activate`, `/purge` `{"confirm": "<id>"}` | `tenant_admin` | own tenant's users only; can't target yourself. Purge answers `202` `{user_id, status: "purging"}`: the user is deactivated at once, the deleter worker deletes their files and revokes their shares in batches of 200, and the audit log gets `admin.user_purge_done` with the counts when it's done |
| `GET/PATCH /v1/platform/tenants[/{id}]`, `POST .../suspend\|activate`, `GET .../usage`, `GET /v1/platform/usage` | `platform_admin` | every tenant |

- **Platform routes are only mounted with `PLATFORM_API_ENABLED=true`.** Compose runs that as `api-internal` on `:8001`, which only the operator console uses. The public API on `:8000` doesn't have them, so keep the internal instance off the internet.
- **Every admin action is audited in the target tenant's log.** The actor is the admin's id, `platform:<id>` for operators, or `system` for the CLI.
- **Sign-in:** SSO access tokens are refreshed quietly, as in the user app (same `OIDC_SCOPE`), within the 8-hour session. An admin whose session ends signs in again and returns to the page they were on.
- **Several instances of either web app share token refreshes through Redis** (`REDIS_URL` on the web apps, as in compose): IdPs that rotate refresh tokens may sign a user out if two instances present the same one, so one instance claims the refresh and the others wait for its result (kept 60 s). What Redis holds is encrypted with the app's `AUTH_SECRET` and keyed by an HMAC of the refresh token, so reading Redis reveals no token. Without `REDIS_URL`, or while Redis is down (a warning in the logs), refreshes are shared per process only, and several instances need sticky sessions: `deploy/edge-nginx.conf` routes each client address to one instance (`hash $remote_addr consistent`); on Kubernetes use the ingress's session affinity. `make oidc-refresh-check` proves it on compose: two web instances behind a round-robin nginx, the mock OIDC provider, a browser firing parallel requests at two token rotations: signed in throughout, one refresh request per rotation (about 4 minutes; compose returns to the dev setup afterwards).

**Usage history:** `tenant_usage_daily` (migration `006`) has one row per tenant per UTC day.

- **Snapshots:** storage, files, versions, active users.
- **Counters from the audit log:** uploads, downloads, searches, questions, LLM tokens.
- The housekeeping worker re-rolls today and yesterday every run, so it's idempotent and late events still count.
  Re-rolling yesterday keeps its snapshots and lowers its storage to the bytes held at the day's end: versions whose
  bytes had arrived by then and that hadn't ended by then (migrations `020` and `021`: `uploaded_at`, `ended_at`); the
  close does the same for the whole month first. A day that has no row yet (no run that day) gets storage 0 and the live files, versions and
  users. Billed storage is never more than a day held (ADR 62). A day before the tenant existed gets no row.
- Series are zero-filled, and snapshot values carry forward over days without a rollup.
- **For billing** (ADR 53): the AI tokens per day and model, input and output apart (`tenant_usage_tokens`, migration `016`: an ask records both and its model, a degraded answer none), and each billing period's **seats**, the tenant's own users who acted at least once (`tenant_seats`; never `system` or an operator acting in the tenant).

**Billing** (ADR 53; the words: GLOSSARY "Billing"). Giodat meters, a billing provider prices and invoices.
A billing period is a calendar month (UTC). Three days after it ends (late rollups are in by then), housekeeping
**closes** it: each tenant's seats (with the list of who), storage (the daily snapshots averaged over every day of the
month, decimal GB-months, 3 decimals rounded down; a day without a snapshot counts as zero, ADR 62) and AI tokens per model, input and output apart, are frozen in `billing_periods`
(migration `017`). A closed period is never recomputed, and the services' database role can't change its numbers.
Until then a period shows its meters so far. Nothing closes until `BILLING_FIRST_PERIOD` is set, and never a month
before it; a month whose close housekeeping missed (it was down) closes on its next run, oldest first, unless it's
older than `BILLING_RETENTION_S` (its record may be gone). A correction to a closed period is an **adjustment**: recorded by an operator with a reason (a
signed amount on one meter: `seats`, `storage`, `ai_input:<model>`, `ai_output:<model>`), audited in the tenant, never
an edit of the frozen numbers; operators apply it at the provider by hand for now. A **purged user**'s seats keep only
when they were erased ("an erased user (purged on <date>)"): lists keep their length and the counts still match, a
day they acted on still counts them once (migration `019`: the user's erased seat), and their id never comes back.
Closed periods and their adjustments are kept `BILLING_RETENTION_S` (10 years), then removed by housekeeping.
Housekeeping then **pushes** each closed period of a tenant linked to a billing customer (`billing_customer_id`, set
by operators on the tenant) to the provider (`BILLING_PROVIDER`): one report per meter, keyed
`<tenant>:<period>:<meter>` so a retry is a no-op there, then marks it sent; a failure is retried on the next run
(`giodat_billing_push_failed_total`, `giodat_billing_unpushed_oldest_seconds`). An unlinked tenant is metered and
closed, never pushed. Tenant admins see their own tenant (`GET /v1/admin/billing?period=`, the console's Billing page):
quantities, seats and adjustments; no prices, customer link, sent status or operator ids. Operators see every tenant
of a period, closed or not (`GET /v1/platform/billing?period=`, `GET /v1/platform/tenants/{id}/billing`), download a
period as CSV (`GET /v1/platform/billing/export?period=`: frozen meters and adjustments per tenant, text cells
neutralised against spreadsheet formulas; audited as `billing.export`, refused if that can't be written) and record adjustments (`POST /v1/platform/tenants/{id}/billing/adjustments`),
on the operator console's Billing pages.

### Rate limits

Token buckets in Redis (one atomic Lua script per check, using Redis server time), applied **per user and per tenant** for each route group:

| Group | Routes | Per user (per min / burst) | Per tenant |
|---|---|---|---|
| `upload` | `POST /uploads`, `POST /uploads/{id}/complete` | 30 / 10 | 600 / 100 |
| `search` | `GET /search` | 120 / 30 | 3000 / 300 |
| `read` | status, download, delete, history, activity, audit | 600 / 100 | 10000 / 1000 |
| `ask` | `POST /ask` | 10 / 5 | 300 / 50 |

**Per client IP, before authentication**, so a flood of bad tokens costs almost nothing:

- Every request spends from a per-IP bucket (`RATE_IP`, 1200/min, burst 200).
- Each `401` spends from a small per-IP auth-failure bucket (`RATE_IP_AUTH_FAIL`, 10/min, burst 20). When that's empty, requests carrying credentials get `429` without their token being checked.
- `/healthz` and `/readyz` are exempt.
- IPv6 clients are limited per /64.
- `X-Forwarded-For` is only believed from `TRUSTED_PROXIES` (CIDRs); the client is the rightmost address that isn't a trusted proxy.
- The web apps call the API from their own servers and forward the browser's address. **List them in `TRUSTED_PROXIES`.** Otherwise all their users share one bucket. Use `IP_LIMIT_EXEMPT` for internal callers that can't forward one.
- **Put a proxy in front of the web apps that replaces `X-Forwarded-For` with the client address** (`proxy_set_header X-Forwarded-For $remote_addr`, see `deploy/edge-nginx.conf`). The web apps forward only the last hop, but Next.js keeps whatever `X-Forwarded-For` the browser sent, so without such a proxy a user can pick any address: dodge the per-IP limits, or fill another address's auth-failure bucket and lock its users out.
- The cheapest place to drop floods is still the edge. `deploy/edge-nginx.conf` has an nginx example with `limit_req`, real-IP handling, and blocking `/metrics` and `/docs`. The kind lab's edge does it with Traefik middlewares (`deploy/k8s/overlays/kind/edge-middlewares.yaml`: 50 requests/s per address with a burst of 400, 200 in flight), above these per-IP limits so they still decide; per-user and per-tenant limits and authentication stay in the API, which needs the user and the tenant to decide.

Override with `RATE_<GROUP>_<USER|TENANT>="per_minute/burst"`, e.g. `RATE_SEARCH_USER=60/20`. Responses carry `X-RateLimit-Limit` / `X-RateLimit-Remaining`; rejections are `429` with `Retry-After`. If Redis is unreachable the limiter fails open by default (`RATE_LIMIT_FAIL_OPEN`), so a Redis outage doesn't take the API down.

### Example

```bash
H="Authorization: Bearer $TOKEN"
SHA=$(sha256sum notes.txt | cut -d' ' -f1); SIZE=$(stat -c%s notes.txt)

# 1. init -> presigned URL
curl -s -H "$H" -H 'Idempotency-Key: 1' -H 'Content-Type: application/json' localhost:8000/v1/uploads \
  -d "{\"filename\":\"notes.txt\",\"size\":$SIZE,\"mime\":\"text/plain\",\"sha256\":\"$SHA\"}"
# 2. upload: multipart/form-data POST to upload.url with every upload.fields entry, file last
#    curl -F key=... -F Content-Type=... -F policy=... (all fields) -F file=@notes.txt <upload.url>
# 3. complete (optional: the storage event does the same)
curl -s -H "$H" -X POST localhost:8000/v1/uploads/<file_id>/complete
# 4. status / search / download / delete
curl -s -H "$H" localhost:8000/v1/uploads/<file_id>
curl -s -H "$H" 'localhost:8000/v1/search?q=kafka&mode=hybrid&k=10'
curl -s -H "$H" localhost:8000/v1/files/<file_id>/download
curl -s -H "$H" -X DELETE localhost:8000/v1/files/<file_id>
```

Files larger than `MULTIPART_THRESHOLD` get `upload.type = "multipart"` with one presigned URL per part. `GET /v1/uploads/{id}` reports `uploaded_parts` and re-signs only the missing parts (resume).

## Tests

Working with Claude Code: `.claude/settings.json` offers the plugins whose review skills CLAUDE.md's
review loop uses (optional; read a plugin's hooks before enabling it).

```bash
uv sync
make hooks                                 # once: lint, types and the unit tests run before a push of main
TEST_DATABASE_URL=postgresql://postgres:dev@localhost:5432/postgres uv run pytest tests/unit tests/integration
                                           # against Postgres (compose's Postgres alone is fine beside kind; without
                                           # TEST_DATABASE_URL: local binaries, then testcontainers)
make lint                                  # ruff: pyflakes, pycodestyle, bugbear, import order (pyproject.toml)
make typecheck                             # ty over giodat, tests, adapter (CI runs both)
make web-test                              # TypeScript: tests, typecheck, lint in every workspace

# the stack tests, on the kind dev stack first
make kind-e2e                              # the API suite, the web app and both admin consoles (Playwright)
make kind-rollout-check                    # the APIs and web apps restart under traffic: no request may fail
make kind-load-probe                       # overload through the edge: 429/503 fast, never 500; the edge's own limit
make kind-upgrade-drill                    # back to the previous release's images, then this tree, under traffic
make kind-restore-drill                    # Postgres restored from the backups outside the cluster, rows compared

# the same suites on compose, the second stack (and CI's e2e.yml)
docker compose up -d --build
make e2e                                   # = E2E_API_URL=http://localhost:8000 uv run pytest tests/e2e -m e2e
make web-e2e                               # Playwright: the web app in a real browser
make admin-e2e                             # Playwright: tenant console (:3000) + operator console (:3002)
```

Run e2e from the host, as your own user (no sudo): presigned URLs are signed for `localhost:8333`.

Playwright's first run on Linux may need the browser's system libraries, once. `sudo` resets `PATH`,
so an nvm-installed `npx` must be passed through:

```bash
cd apps/web && sudo env "PATH=$PATH" npx playwright install-deps chromium
```

**Tests against Postgres** (ADR 65). Every repository and service test runs against the real Postgres adapter (the other external systems are memory doubles: storage, Kafka, Elasticsearch, ClamAV, Redis, the billing provider), on a temporary database migrated with the real migration tool, emptied for each test, found in this order:

1. `TEST_DATABASE_URL`: an existing server; a fresh database is created and dropped.
2. Local Postgres binaries: a throwaway cluster.
3. `testcontainers` with Docker: a `postgres:16.15@sha256:f9a7b9ebf6f56201f949db745e47bc423c0f0f8294bafe991cc10bf74b029657` container.

With none of them available, the tests that need it are skipped. CI sets `GIODAT_REQUIRE_POSTGRES=1` so they can't be.

The deploy tests (`tests/unit/test_deploy_config.py`) check the kind overlay as Argo CD renders it: kustomize, Argo CD's version, runs in Docker (ADR 66). Without Docker they skip; `GIODAT_REQUIRE_KUSTOMIZE=1` (the pre-push hook) fails them instead.

**Browser tests** (`apps/web/e2e`, see its README) drive the web app through the whole stack. They cover upload → ready → search → download → ask → delete, rejections, malware, duplicates, retry and cancel, versions and conflicts, and sharing between two users. CI (`.github/workflows/e2e.yml`) is written to run both e2e suites on every PR, on a disposable runner VM (`deploy/ci-runner`), keeping Playwright traces and videos of failures; that runner isn't built yet (STATUS), so they run by hand: `make kind-e2e`, and compose's before a release.

## Configuration reference

Every setting is an environment variable read by `Settings.from_env()` (`giodat/config.py`); `tests/unit/test_docs.py`
fails if one isn't documented here. Settings with their own section (embeddings, rate limits, timeouts and capacity,
self-healing) are described there; this table lists the rest. Defaults are for running outside compose; compose sets
its own values in `docker-compose.yml`.

| Setting | Default | What |
|---|---|---|
| `DATABASE_URL` | `postgresql://postgres:dev@localhost:5432/search` | Postgres (services connect as the `giodat_app` role; `migrate` as the schema owner `giodat_owner`; `db-roles` as a superuser) |
| `DB_OWNER_PASSWORD` / `DB_APP_PASSWORD` | (empty) | `db-roles` only: the passwords of the schema owner and the services' login, set when it creates them (never reset: rotating is the RUNBOOK's) |
| `BILLING_FIRST_PERIOD` | (empty: billing off) | The first billing period closed and billed, `YYYY-MM` (the first full month after the release that started metering): earlier months never close |
| `BILLING_PROVIDER` | (empty: none) | Where closed periods are pushed: empty (they wait, metered) or `file` (`BILLING_EXPORT_PATH`, a JSON line per meter: the lab's stand-in for a billing provider) |
| `BILLING_EXPORT_PATH` | `billing/reports.jsonl` | The `file` provider's file |
| `BILLING_RETENTION_S` | 315576000 (10 years) | How long closed billing periods and their adjustments are kept (your accounting rules) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | (empty: tracing off) | OpenTelemetry collector or Jaeger, OTLP over HTTP (`/v1/traces` is appended): see Observability |
| `DATABASE_READ_URL` | (empty: `DATABASE_URL`) | A replica for the reads that tolerate its lag: the audit log reader, usage, tenant stats (never a read of something the request just wrote) |
| `KAFKA_BOOTSTRAP` | `localhost:19092` | Kafka brokers (`localhost:19092`: compose's broker from the host, which needs a user too: `KAFKA_SECURITY_PROTOCOL=SASL_PLAINTEXT` and one of `kafka-setup`'s) |
| `KAFKA_SECURITY_PROTOCOL` | `PLAINTEXT` | `PLAINTEXT` (a service that doesn't use Kafka), `SASL_PLAINTEXT` (compose's services: `kafka:9094`, users and ACLs from `kafka/access.json` by `kafka-setup`) or `SASL_SSL` (the kind lab: Strimzi, TLS); checked at start |
| `KAFKA_USERNAME`, `KAFKA_PASSWORD`, `KAFKA_SASL_MECHANISM` | empty, empty, `SCRAM-SHA-512` | this service's own Kafka user, required with `SASL_*` (and refused without it); each user's ACLs allow only its topics and consumer group (the s3-event adapter reads the same settings) |
| `KAFKA_CA_CERT` | empty | the CA file the brokers' certificate is checked against (`SASL_SSL` with a private CA, e.g. Strimzi's); must exist |
| `ES_URL` | `http://localhost:9200` | Elasticsearch |
| `ES_INDEX_ALIAS` | `chunks` | the alias searches and writes go through (`reindex --swap` moves it) |
| `ES_CA_CERT` | empty | the CA file Elasticsearch's certificate is checked against, for an `https://` `ES_URL` with a private CA (the kind lab's ECK); empty: the system's CAs. Checked at start: the file must exist |
| `ES_USERNAME`, `ES_PASSWORD` | empty | this service's own Elasticsearch user, (Elasticsearch has security on: compose's users come from `init-es`, the kind lab's from Terraform): set both or neither, each service its own user with only the rights it needs |
| `ES_TIMEOUT_S` | 30 | timeout for index writes and deletes (workers); searches use `ES_SEARCH_TIMEOUT_S` |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis, for rate limits |
| `RATE_LIMIT_BACKEND` | `redis` | `redis`, `memory` (per process) or `off` |
| `CLAMD_HOST` / `CLAMD_PORT` | `localhost` / 3310 | ClamAV daemon |
| `S3_ENDPOINT` | `http://localhost:8333` | object storage, as the services reach it |
| `S3_PUBLIC_ENDPOINT` | `http://localhost:8333` | object storage, as browsers reach it (presigned upload URLs are signed for this host) |
| `S3_REGION` | `us-east-1` | storage region |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | `devkey` / `devsecret` | storage credentials, one key per service ("Credentials per service") |
| `UNTRUSTED_BUCKET` / `CLEAN_BUCKET` / `QUARANTINE_BUCKET` | `uploads-untrusted` / `uploads-clean` / `uploads-quarantine` | uploads before scanning / after scanning / rejected uploads (expire after 30 days) |
| `ARTIFACTS_BUCKET` | `uploads-artifacts` | extracted text (`artifacts/<key>/chunks.json`), apart from what users download (ADR 70; artifacts older releases wrote to `CLEAN_BUCKET` are still read from there until `admin move-artifacts` moves them). Create it before rolling this release out (`init-buckets` does; elsewhere, with the storage identities' rights in `seaweedfs/s3.json`) |
| `UPLOAD_METHOD` | `post` | `post` (presigned POST whose policy pins the size) or `put` (for stores without POST policies) |
| `S3_SIGN_CHECKSUM` | `false` | sign the SHA-256 into upload URLs so storage verifies it (`true` on AWS S3) |
| `PART_SIZE` | 16 MiB | multipart part size (compose: 5 MiB, S3's minimum) |
| `PRESIGN_TTL_S` | 900 | lifetime of presigned upload and download URLs |
| `RECONCILE_AFTER_S` | 600 | a pending upload this old is finalized by the reconciler (its storage event was lost) |
| `TENANT_QUOTA_BYTES` | 10 GiB | storage quota for a tenant created on its first sign-in |
| `CHUNK_OVERLAP` | 50 | words shared by consecutive chunks (`CHUNK_WORDS` per chunk) |
| `QUICK_BACKOFF_S` | 0.2 | delay before the first in-process retry (doubles each time; see `QUICK_RETRIES`) |
| `AUTH_MODE` | `jwt` | `jwt`, or `dev-headers` for local experiments only (needs `ALLOW_INSECURE_DEV_HEADERS`, see "Auth") |
| `ALLOW_INSECURE_DEV_HEADERS` | `false` | second switch for `AUTH_MODE=dev-headers`; without it the service refuses to start |
| `JWT_ALGORITHMS` | `RS256` | accepted token algorithms (compose: `HS256` with a dev secret) |
| `JWT_LEEWAY_S` | 30 | clock skew allowed when checking token expiry |
| `JWT_REQUIRE_EMAIL_VERIFIED` | `true` | use a token's email only with `email_verified: true` (see "Auth") |
| `JWT_PLATFORM_ADMIN_ROLE` | `platform_admin` | the `roles` claim value for platform operators (only where `PLATFORM_API_ENABLED`) |
| `PLATFORM_API_ENABLED` | `false` | serve the cross-tenant `/v1/platform/*` routes (the internal instance only) |
| `API_DOCS_ENABLED` | `false` | serve `/docs`, `/redoc` and `/openapi.json` |
| `METRICS_ON_API_PORT` | `false` | also serve `/metrics` on the API port (normally only on `METRICS_PORT`) |
| `METRICS_PORT` | `9100` | the internal port every process serves `/metrics` on (not published) |
| `LOG_LEVEL` | `INFO` | the logs' level: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` (anything else is refused at start) |
| `LOG_FORMAT` | `json` | `json`: JSON lines with the trace id; `text`: plain lines, for a terminal (anything else is refused at start) |
| `OCR` | `none` | `tesseract`: OCR of scanned pages, in the extract worker (in the `extractor` sandbox); `none`: no OCR (anything else is refused at start) |
| `ES_REFRESH` | `false` | Elasticsearch's refresh after each write: `false` (production), `true` or `wait_for` (only for tests that search right after indexing) |
| `MIGRATIONS_DIR` | the repo's `migrations/` | where `migrate` reads its `NNN_name.sql` files (`migrate --dir` overrides it) |
| `AUDIT_RECORD_SEARCHES` | `true` | record searches and asks in the audit log (usage counts searches from it) |
| `LLM_BACKEND` | `extractive`, or `anthropic` when `ANTHROPIC_API_KEY` is set | what answers `ask`: Claude, a local model through Ollama (`ollama`), or quoting the sources without an LLM |
| `OLLAMA_URL` / `OLLAMA_MODEL` | `http://ollama:11434` / `ministral-3:3b` | the Ollama server and model for `LLM_BACKEND=ollama` (`docker-compose.ollama.yml`) |
| `OLLAMA_API_KEY` | (empty) | the bearer key of an Ollama behind an API gateway (the kind lab: `deploy/llm`, reached like Claude's API); never logged |
| `OLLAMA_CA_CERT` | (empty: the system's) | the CA that gateway's HTTPS certificate is signed by; must exist when set |
| `LLM_MAX_TOKENS` | 800 | maximum answer length from the LLM |

## Production swaps

| Dev | Production |
|---|---|
| HS256 dev secret | `JWT_JWKS_URL` from your IdP, RS256 |
| SeaweedFS + `adapter/` | S3 with bucket notifications → SQS/Kafka (finalizer code unchanged) |
| `embeddings` service on CPU (`multilingual-e5-small`) | The same server on a GPU image, or a larger model (then rebuild the index) |
| `extractor` container (no network, read-only, rlimit'd child per request) | The same in its own pod (Kubernetes: a NetworkPolicy with no egress, ingress only from extract workers), under gVisor (`runsc`) or Firecracker (ADR 28) |
| Dev passwords and keys in `docker-compose.yml` / `seaweedfs/s3.json` | Per-service credentials from a secret store; IAM policies per service |
| Single Redis | Managed Redis with a replica (the limiter fails open meanwhile) |
| `files-proxy` nginx on `:8334` | CDN on a separate registrable domain with a response-headers policy |
| `pgbouncer/` with the dev password in `userlist.txt` | Your pooler (or the platform's, e.g. CNPG's Pooler, RDS Proxy): users looked up with `auth_query` or listed as SCRAM secrets, never plain passwords; the login's password generated |
| Single-node ES / Kafka | Replicated clusters, index aliases per tenant tier |

## Upload size enforcement

- **Single uploads:** these are a presigned **POST** whose signed policy pins the key, the `Content-Type` and the **exact byte size**, so the store refuses anything else before storing it. Set `UPLOAD_METHOD=put` only for stores without POST-policy support; the finalizer still verifies size and checksum afterwards.
- **Multipart:** presigned part URLs can't pin a size, so `complete` checks every part's size against the declared size before assembling. On a mismatch the file is `rejected` at once, and the deleter aborts the upload (freeing the parts) moments later, from the rejection's deletion message.

## Search access check

The index is eventually consistent: deletes and share revocations reach Elasticsearch through workers. Every search therefore re-checks its candidate files against Postgres in one query (indexed, same tenant, owned by or shared with the caller) before returning anything. `giodat_search_results_filtered_total` counts how often the index was behind.

## Elasticsearch routing by tenant

With `ES_ROUTE_BY_TENANT=true`, chunks are written with `routing=<tenant_id>` and every search, kNN and facet query sends the same routing, so it reads the shard that holds the tenant instead of every shard. That matters once the index has many shards. Share and delete updates still go by `file_id` across all shards; they're correct, just not routed. Routing only picks shards: the tenant filter still applies to every query, since other tenants share the shard. Keyword scores shift a little, because BM25 term statistics are per shard and a shard now holds a few tenants rather than a random slice of all of them; results are fused by rank, which softens this, but compare results on real data before switching.

Turn it on only for an index built for it. An existing multi-shard index has its chunks placed by `_id`: routed writes would put a second copy on another shard, and routed searches would miss the old one. (With the single shard of `es/chunks-index.json`, everything is on shard 0 either way.) To switch, rebuild into a new index (next section) with `--route-by-tenant --shards N`: it requires routing on the new index (`"_routing": {"required": true}`), so a write without routing fails instead of landing on the wrong shard. Then set `ES_ROUTE_BY_TENANT=true` on every app container before starting the workers again. For very large tenants, add `"index.routing_partition_size"` (more than 1, fewer than the shards) to the template (`--mapping`) to spread each tenant over several shards.

Turning it back off is the same rebuild with `--no-route-by-tenant`, because a `required` routing index refuses unrouted writes.

## Embeddings

Search embeds the query (API) and every chunk (`worker-index`, `reindex`) with one model, served by the `embeddings` service: Hugging Face's text-embeddings-inference on CPU with `intfloat/multilingual-e5-small` (multilingual, 384 dimensions, reads 512 tokens per chunk; the model revision is pinned in compose).

| Setting | Default | Notes |
|---|---|---|
| `EMBEDDER` | `hashing` | `http` (the embedding service; compose) or `hashing` (word hashing, no model: tests and dev without the service; not semantic) |
| `EMBEDDING_URL` | (empty) | the service, required with `EMBEDDER=http` |
| `EMBEDDING_MODEL` | `intfloat/multilingual-e5-small` | what the service runs; recorded in the index (`_meta`) |
| `EMBEDDING_DIMS` | 384 | must match the model and the index mapping |
| `EMBEDDING_QUERY_PREFIX` / `EMBEDDING_DOCUMENT_PREFIX` | (empty) | e5 models: `"query: "` / `"passage: "` |
| `EMBEDDING_TIMEOUT_S` | 60 | per batch of 8 chunks (`worker-index`, `reindex`) |
| `EMBEDDING_QUERY_TIMEOUT_S` | 2 | per search query; past it, search answers keyword-only |
| `EMBED_BUDGET_S` | 600 | per file (compose: 180, ~1,200 chunks on CPU). Chunks past it are indexed without a vector: keyword search finds them, vector search doesn't. With `EMBEDDING_TIMEOUT_S` it must stay below `STUCK_AFTER_S` and Kafka's 900 s poll interval (checked at startup), or a huge file would be handed out again and start over, forever |

- **One model per index.** Each index records the model its vectors came from (indexes from before this have none and count as `hashing`). While the live index's model differs from `EMBEDDING_MODEL`, search answers keyword-only and logs why, `/readyz` reports `embedder` not ok, and the index worker stops (at startup, and at the next message if the index changes under it: the message is left in Kafka, not retried or failed). Rebuild the index with the new model (next section); the API notices the swap within a minute, no restart needed.
- **Load:** the service runs one batch at a time on CPU, so a query waits for the batch in progress. Measured on 6 cores: a batch of 8 chunks takes ~1.1 s (32 took 5.5 s, which made queries wait ~5.3 s while indexing), a query alone ~30 ms. Hence small document batches and the short query limit. That's ~7 chunks/s for all indexing together (a 300-page PDF: ~1.5 min; a 1,000-file folder of ~20 chunks each: ~45 min until all are searchable; a reindex of 100k chunks: ~4 h). More index workers don't help; more CPU or the service's GPU image does (same model: no reindex). Watch `giodat_index_chunks_unembedded_total`: above zero, files are hitting `EMBED_BUDGET_S`.
- **The model it serves:** `/readyz` reports `embedder` not ok if the service's own `model_id` (`GET /info`) isn't `EMBEDDING_MODEL`.
- **The service down:** search answers from the keyword half alone (`giodat_search_vector_skipped_total{reason="embedder_error"}`); indexing is retried (retry tiers, then the reconciler).
- **Switching models:** stop the index workers, set the new model on every app container (and the `embeddings` service), rebuild with `--swap`, start the workers.

**Behaviour under load:** `make load-ingest` restarts the stack with scaled-down reconciler thresholds
(`docker-compose.load.yml`: `STUCK_AFTER_S` 150 s, 2 attempts), uploads 600 small files from 40 users of one tenant
(respecting the rate limits like the web app: waits `Retry-After` on 429), and waits until every file ends: the
backlog must outlast `STUCK_AFTER_S` x `MAX_STAGE_ATTEMPTS` and still every file must end indexed, with no
duplicates, the quota adding up and `delayed` shown while waiting. Held also needs proof the reconciler's backlog
branch ran: Prometheus (`PROMETHEUS_URL`, default compose's `http://localhost:9090`) must show its `backlog` count
above zero during the run. Exit 0 held, 1 broken (a file of this run didn't end indexed, the file list (a missing or
duplicate file), the quota, no file shown `delayed` while it waited, a sampled file not found by search), 2
inconclusive (the backlog drained too fast or no file waited in one status long enough: raise `LOAD_FILES`; or
Prometheus has no answer). It restores the normal settings afterwards, however it ends. About 20 minutes; not a
test, not in CI.

**Overload:** `make load-probe` (about 2 minutes, against the running stack as configured) puts a few documents into
a fresh tenant, then sends bursts far past the per-user limits: 400 searches from 5 users over 64 connections, 60
questions from 3 users over 30. Every answer must be `200` (for ask possibly degraded: the passages quoted), `429` or `503`, with `Retry-After` on every `429` and
`503`; each burst must reach its users' limit (not only the per-IP guard); immediate rejections (`429`, a `503`
busy: no answer slot) must come faster than the burst's accepted answers; nothing may outlast the budget (search 10
s; ask the API's `LLM_TIMEOUT_S`, which the make target reads from the running API, plus 10 s); afterwards `/readyz`
is ok, a fresh user's search is served and the documents' owner gets a real answer with a citation. It prints why
requests were rejected. Exit 0 held, 1 broken, 2 inconclusive (a burst reached no user's limit). Not a test, not in
CI.

**Measuring search quality:** `make search-eval` uploads a fixed corpus (12 short documents, English and German) into a fresh tenant and runs 22 queries with known answers per mode. Run it before and after changing the model, chunking or fusion. Baseline (2026-11-03, `multilingual-e5-small`):

| Queries | Keyword hit@1 | Vector hit@1 | Hybrid hit@1 | Hybrid hit@3 |
|---|---|---|---|---|
| all (22) | 55% | 86% | 82% | 91% |
| exact keywords (3) | 100% | 100% | 100% | 100% |
| paraphrases, EN + DE (13) | 69% | 100% | 92% | 100% |
| cross-lingual, DE→EN and EN→DE (6) | 0% | 50% | 50% | 67% |

The corpus is small (near the ceiling for paraphrases), so it catches regressions, not fine differences. Hybrid trails vector alone by one query: a keyword match on the wrong document can outrank the right one in the fusion.

## Rebuilding the search index

Elasticsearch only holds what Postgres and the artifacts (`artifacts/<key>/chunks.json`) already say, so `python -m giodat reindex` rebuilds it from them: for a new embedding model (old and new vectors can't be mixed), tenant routing, a mapping fix, or a lost cluster. It writes every live file's current version into a new index, re-embedded with the configured embedder (`EMBEDDER`, `EMBEDDING_DIMS`), checks the new index's count, and with `--swap` moves the `chunks` alias to it in one atomic step.

1. Stop the workers that write to the index (`worker-index`, `worker-acl`, `worker-deleter`). Their messages wait in Kafka, and search keeps answering from the old index.
2. Rebuild, from a container with the index worker's access (database, read on the artifacts bucket, and on the clean one while artifacts move there: ADR 70), as Elasticsearch's admin user (the index worker's own user may not create indices or move the alias; the password is compose's dev value, `init-es`):
   `docker compose run --rm -e ES_USERNAME=giodat-admin -e ES_PASSWORD=dev-es-admin-password worker-index python -m giodat reindex --into chunks-v2 --swap`
   Options: `--shards N`, `--route-by-tenant` / `--no-route-by-tenant` (default: `ES_ROUTE_BY_TENANT`), `--mapping FILE` (default `es/chunks-index.json`). Without `--swap` it only builds and checks; run it again with `--swap` to switch.
3. If you changed the embedder or routing, set it on every app container. Start the workers again: their queued messages are idempotent and read the current state from Postgres.
4. Once search looks right, delete the old index (the report lists it under `left`).

Compose's `init-es` only creates `chunks-v1` and the alias when the alias doesn't exist yet, so `make up` / `docker compose run` after a swap leave it alone. Any other bootstrap script that adds an index to the alias unconditionally would put two indexes behind it, and every write to the alias would fail.

New uploads aren't searchable between steps 1 and 3. It refuses to switch when the new index holds fewer chunks than it wrote (writes were lost), or more (leftovers from an earlier run into the same index, e.g. files deleted since: delete the index and rebuild). A crashed run can be repeated into the same index: documents have fixed ids. Files whose artifact is missing are listed under `missing_artifacts` and not indexed.

## Observability

- **Metrics (Prometheus):**
  - Every process, the API included, serves `/metrics` on `METRICS_PORT` (9100), an internal port that isn't published. The API's public port has no `/metrics` unless `METRICS_ON_API_PORT=true`. Compose runs Prometheus at http://localhost:9090 with the alert rules from `observability/alerts.yml`.
  - HTTP metrics: requests and latency by route template.
  - Pipeline: per-stage outcomes (ok/dlq), latency and retries, outbox publish rate and oldest-unsent age, reconciler actions (`outage`: files left waiting out an outage), and per stage `giodat_stage_stalled` (files wait, none got through for `STUCK_AFTER_S`) and `giodat_stage_outage` (its workers report a dependency down).
  - Also: file status transitions, upload rejections, rate-limit rejections and backend errors, and the search access-check drops.
- **Alerts:** outbox backlog, dead letters, files failing after retries, lost storage events, 5xx rate, search p99, rate limiter down, slow stages, consumer lag, a worker down (`WorkerDown`, pages), a stalled stage (`StageStalled`, pages), an outage flag up for over an hour (`StageOutageLong`). Security signals: bursts of rejected logins (`AuthFailureBurst`) or forbidden requests (`AccessDeniedBurst`), the per-IP guard cutting a client off (`IpGuardCutOff`), the edge refusing requests before they reach the API (`EdgeRefusingRequests`, kind's Traefik), quarantined malware (`MalwareUploaded`, from `giodat_scan_rejected_total`), and a deletion or purge the deleter refused because Postgres doesn't back it (`DeleterRefusedMessage`, pages: a forged message). The relay or the reconciler up while every run fails for 10 minutes (`PeriodicJobFailing`, pages, from `giodat_periodic_last_success_timestamp_seconds{task}`). Housekeeping: a run with every job done missing for over 3 hours (`HousekeepingNotCompleting`), a job failing 3 times in 3 hours (`HousekeepingJobFailing`, from `giodat_housekeeping_job_failed_total{task}`); billing's daily numbers depend on its runs. Every rule's `runbook_url` names its section of `docs/RUNBOOK.md` (`tests/unit/test_docs.py` checks it exists). The rules have unit tests: `make alerts-test` (`observability/alerts.test.yml`, also in CI). Prometheus reads the rules at start: after changing them, `docker compose restart prometheus`.
- **Logs:** JSON lines (`LOG_FORMAT=json`) with a `trace_id`.
- **Tracing:** the trace id comes from `X-Request-Id` (or is generated) and is echoed back in the response. It's stamped into every outbox message, travels through Kafka, and is restored by each worker. Search the logs for one id to see a file's whole journey from upload to indexed.
- **Distributed tracing (OpenTelemetry):** with `OTEL_EXPORTER_OTLP_ENDPOINT` set (compose and the Kubernetes manifests: Jaeger, UI on http://localhost:16686), every API request is a server span named by its route template (`GET /v1/files/{file_id}`), every pipeline message a consumer span (stage, `file_id`, outcome), every reconciler and housekeeping run a span; their Postgres, HTTP (Elasticsearch, embeddings, the LLM) and S3 calls are child spans. The trace id is the log's `trace_id` (when it's 32 hex characters, as generated ones are), so one id finds the logs and the trace. A file's pipeline is one trace from its storage event on (finalizer, scan, extract, index); the upload request is a trace of its own (the bytes go from the browser to storage, and the storage event carries no trace id). A database, HTTP or S3 call is recorded only inside one of these spans (the relay's polling would otherwise be thousands of one-span traces). Exporting never slows or fails a request (batched, dropped if the collector is down); the extractor (no network) exports nothing.
- **Kafka consumer lag:** compose runs `kafka-exporter`; Prometheus scrapes `kafka_consumergroup_lag_sum` per `giodat-*` group. `ConsumerLagHigh` fires when a stage has been over 100 messages behind for 15 minutes, stuck or too slow (the retrier is excluded: holding retries is its job); `KafkaLagUnmonitored` when the exporter is down.

Don't expose port 9100 publicly.

## Self-healing and housekeeping

- **Reconciler** (`worker-reconciler`):
  - `pending` uploads with a lost storage event are finalized, or expired after `PENDING_TTL_S`.
  - Files stuck in `uploaded`, `scanned` or `extracted` for `STUCK_AFTER_S` (message lost or dead-lettered) get their stage message re-published, up to `MAX_STAGE_ATTEMPTS` times. After that they're marked `failed` with a reason, so users are never left waiting.
  - A file can also wait that long simply because it's queued behind a backlog (a folder drop, CPU-bound embedding at ~7 chunks/s). While the stage keeps moving other files on (some file left that status within `STUCK_AFTER_S`), the reconciler still re-publishes waiting files (in case one really was lost; behind the original it's a no-op) but doesn't count it, so a backlog never fails files. What does count, backlog or not: each time a stage dead-letters the file's message (it failed through every retry tier). So a file that fails every time ends `failed` after `MAX_STAGE_ATTEMPTS`, and a stage that has stopped moving (dead worker) runs its files into the same limit. Metric: `giodat_reconciler_actions_total{action="backlog"}`.
- **Partitions:** every topic has 12 (`kafka/access.json`'s `partitions`, for compose's setup and kind's topics alike; Kafka only ever raises it, and the consumers take messages in any order). A stage works on at most that many files at once, one per partition, however many workers run; each worker handles one at a time, so a stage scales by its workers' replicas, up to that count. One tenant's bulk upload still queues ahead of others in every partition it fills; a per-tenant cap comes before bulk import (STATUS).
- **Retries without blocking** (`worker-retrier`): when a stage handler fails with a transient error, it gets `QUICK_RETRIES` (2) immediate retries, about half a second in total. After that, the message moves to a delayed retry topic and the offset is committed, so the rest of the partition keeps flowing. The tiers are `RETRY_TIERS`, default `30s,2m,10m`, giving topics `files.retry.30s`, `files.retry.2m` and `files.retry.10m`. The retrier sends each message back to its stage when due. It pauses a partition instead of sleeping, so a long tier never holds up a short one. After the last tier the message goes to `files.dlq`, and the reconciler takes over as before.
  - The tiers must add up to less than `STUCK_AFTER_S`, which is checked at startup. Otherwise the reconciler would start a second retry chain for the same file.
  - Retries can reach a stage after newer messages for the same file. That's safe because every handler re-reads the file's state first.
  - Metrics: `giodat_stage_retries_total{kind}`, `giodat_retry_released_total` and `giodat_retry_lateness_seconds`. Alerts: `PipelineRetryStorm` and `RetrierLagging`.
- **Outbox relay:** claims rows with `FOR UPDATE SKIP LOCKED`, so several relays can run safely. Rows are marked sent only after Kafka acks.
- **Housekeeping** (`worker-housekeeping`, hourly): deletes sent outbox rows older than 7 days and expires idempotency keys after 24 h. It also aborts multipart uploads older than `MULTIPART_MAX_AGE_S` (26 h; must be longer than `PENDING_TTL_S`). These are orphans, for example when the database write failed right after the upload was created. Each job runs on its own (one failing is logged and skipped, the rest still run), and the outbox and audit purges delete in batches of 10,000 rows (audit: after dropping whole months, see above), so a large backlog (e.g. after lowering `AUDIT_RETENTION_S`) never hits the statement timeout. The usage rollup and the billing close's settling read every tenant at once, so they run with a statement timeout of 120 s, for their own transaction only.
- **Abandoned multipart uploads**:
  - If setting up an upload fails after the multipart upload was created, it's aborted on the spot.
  - The upload bucket gets a lifecycle rule (`seaweedfs/lifecycle.json`) that aborts incomplete multipart uploads after a day, on S3 or MinIO. If your storage ignores that rule, the housekeeping sweep does the same job.
  - If you raise `PENDING_TTL_S` above a day, raise `DaysAfterInitiation` too.
- **Quota:** `tenants.used_bytes` is reserved with a single conditional `UPDATE` in the insert transaction (O(1), race-free). Bytes are released in the same transaction that moves a file to rejected, failed, expired or deleted. Migration `004` backfills the counter.

## Target load

What designs are sized for (CLAUDE.md, "Production practice"): a first production year, with room to grow ten times
in tenants. Agreed 2026-11-23; not yet measured on a production-like environment (`docs/STATUS.md`).

| | Target | Where it comes from |
|---|---|---|
| Tenants | 500 active; designs hold 5,000 | rollup and settling measured at 5,000 tenants, 3M versions (STATUS "Measured") |
| Users | 20,000; ~40 per tenant, 2,000 in the largest | |
| Files | 2M files, 3M versions; 200k files in the largest tenant | settling's `shortcut:` holds to ~30M versions |
| Storage | ~2 TB (~4 GiB per tenant) | `TENANT_QUOTA_BYTES` 10 GiB |
| Uploads | 1 file/s on average; peaks of 10 files/s for 10 min | the `upload` group's per-tenant limit (600/min); 12 partitions |
| Searchable | p95 within 5 min at the average rate; a peak drained within 1 h | needs the embeddings service's GPU image (its "Load" note above) |
| Searches | 50/s at peak, p95 under 1 s | the `search` group's per-tenant limit (3,000/min) |
| Asks | 2/s at peak, p95 under 30 s; beyond, the extractive fallback | `ASK_MAX_CONCURRENT`, `LLM_TIMEOUT_S` |
| Availability | 99.9% a month (~43 min down) | |
| Data loss / recovery | at most 5 min lost (RPO); back within 1 h (RTO) | WAL archiving, the restore drill (`make kind-restore-drill`) |

## Timeouts and capacity

| Setting | Default | Effect |
|---|---|---|
| `API_THREADS` | 64 | AnyIO thread pool for sync endpoints, per process |
| `DB_POOL_MAX` / `DB_POOL_TIMEOUT_S` | 10 / 5 s | waiting longer for a connection returns `503 Retry-After: 2` |
| `DB_STATEMENT_TIMEOUT_MS` | 5000 | Postgres cancels slow queries; sent per connection. `0`: not sent, for PgBouncer (it refuses the `options` that carry it): the login role holds the timeout instead (`db-roles` sets it from this setting: `ALTER ROLE ... SET statement_timeout`) |
| `S3_CONNECT_TIMEOUT_S` / `S3_READ_TIMEOUT_S` | 5 / 30 | boto3 timeouts |
| `ES_SEARCH_TIMEOUT_S` | 5 | client timeout for searches; ES is also told to stop at ~4.5 s |
| `ES_ROUTE_BY_TENANT` | false | route chunks and searches to the tenant's shards; needs an index built for it (see "Elasticsearch routing by tenant") |
| `EXTRACT_TIMEOUT_S` | 60 | text extraction subprocess is killed after this, with every tool it started (also the limit for OCR of one page). Set it on the `extractor` too, which enforces it (compose: `x-extract-limits`) |
| `EXTRACT_MEM_BYTES` | 1073741824 | memory limit of one sandbox (1 GiB); likewise on the workers and the `extractor` |
| `EXTRACT_SOCKET` | (empty) | Where the `extractor` service listens: a Unix socket path (compose: `/run/extract/extract.sock`) or `tcp://host:port` (Kubernetes: the extractor in its own pod with no egress, ADR 28); empty runs the sandbox as a local subprocess (tests, dev without compose). The extractor's `--socket` takes the same forms |
| `OCR_BUDGET_S` | 600 | OCR for a file stops after this; the pages done so far are indexed, the rest keep their (empty) text. With `EXTRACT_TIMEOUT_S` it must stay below `STUCK_AFTER_S` and Kafka's 900 s poll interval (checked at startup), or a long scan would be redelivered and start over |

Scale the API with more processes or replicas. Keep `DB_POOL_MAX × processes` under Postgres `max_connections`, or put PgBouncer (transaction mode) in between, as compose and the kind lab do: then only its pool size counts against Postgres.

## Known limitations

- OCR (poppler + tesseract) runs in the same rlimit'd sandbox process as text extraction, one page per call, each capped to what's left of `OCR_BUDGET_S` (and `EXTRACT_TIMEOUT_S`). A page whose OCR crashes or times out keeps its embedded text; the file is still indexed.
- The `extractor` runs up to `--concurrency` sandboxes at once (default 1; memory: N × `EXTRACT_MEM_BYTES`). Production: its own pod or service with no egress (ADR 28), sized like here. Extract workers sharing one (`--scale worker-extract=N`) need `--concurrency N`: a request that gets no slot within `EXTRACT_TIMEOUT_S` is answered "busy" and retried later. If it's down, extract messages are retried (then dead-lettered), not failed.
- OCR runs on PDF pages with under 50 characters of embedded text, and only ever adds text: it's kept when it's more than twice as long as the embedded text (a scanned page, or an image full of text). A re-read of short real text, which tesseract sometimes misreads (`z`→`2`, an extra character), is dropped, so exact search still finds the real words.
- Chunks are 300 words (`CHUNK_WORDS`), split on whitespace; the embedding model reads 512 tokens and truncates the rest. Most European languages fit; for text without spaces between words (Chinese, Japanese, Thai) a "word" can be a whole sentence or page, so most of such a chunk isn't embedded (keyword search still finds it). Changing the chunking needs extraction to run again, not just a reindex.
- Chunks split on whitespace, so a file without any (a base64 dump, minified JSON saved as `.txt`) is one huge chunk. Search highlights only its first 1,000,000 characters (`max_analyzed_offset`; past that Elasticsearch would fail the whole search), and the embedding model reads only its first 512 tokens.
- Dead versions don't count against the quota, so their bytes don't stay either: a version that fails (extraction, or stuck in a stage) is purged by the deleter at once. Rejected uploads are kept in `uploads-quarantine` for inspection for 30 days (`seaweedfs/quarantine-lifecycle.json`, applied by `init-buckets`; SeaweedFS accepts the rule, enforcement after 30 days unverified). Storage without lifecycle rules needs another expiry for that bucket.
- PDFs over 2,000 pages (`max_pages`, not configurable) are counted, not extracted, and rejected as `too_many_pages`.
- Keep `MAX_FILE_BYTES` under ClamAV's `StreamMaxLength` (25 MB default), or raise both. A file clamd refuses for its size is rejected as `too_large` ("too large for the virus scanner"), not retried.
