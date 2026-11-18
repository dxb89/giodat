# Design log

Decisions made while designing and building Giodat (named searchsvc until 2026-11-05; older entries keep that name), in order, with the reasoning.
Read this before changing architecture.

Entries are history: append, don't edit. When a decision changes, add a new entry that names the old one
and says what changed and why. The only edits to an old entry are corrections of facts it got wrong.

## 1. Core search architecture
- **Document-sharded inverted index** (each shard holds full docs) over term sharding: simpler,
  even load, writes touch one shard; cost is scatter-gather on every query → mitigated by
  replicas, caching, hedged requests, partial results.
- **Capacity reference** (1B docs, 5k QPS): ~100 × 30 GB shards, ~75 × 16-core nodes; size is
  driven by CPU from fan-out, not storage. Tail latency: with 100 shards, query p50 ≈ shard p99.
- **Hybrid search**: BM25 + vectors fused with **reciprocal rank fusion in the app** (works on
  any ES license, testable in memory). Vectors: 384-dim, **int8_hnsw pinned in the mapping**
  (newer ES defaults ≥384 dims to bbq_hnsw). Default embedder is a hashing embedder (no
  model download; lexical-ish); `EMBEDDER=sentence-transformers` for real semantics (since replaced by the `embeddings` service, see 19).
- **Index chunks, not files** (~300 words, 50 overlap, page metadata); collapse to best chunk per file.

## 2. Upload path
- **Direct-to-storage via presigned URLs**; API never proxies bytes.
- **Presigned POST with exact `content-length-range`** for single uploads (PUT can't limit size);
  multipart part sizes validated at `complete`, upload aborted on mismatch.
- **Completion is a trust boundary**: `complete` only HEADs and enqueues a finalize request; the
  finalizer worker verifies size + SHA-256 (storage-side checksum fast path when available).
  Hashing never runs on API threads.
- Storage events are hints (at-least-once, unordered); **reconciler** backstops lost events.
- **Untrusted bucket → scan → write the scanned bytes (re-checked against the declared SHA-256) to the clean bucket**; nothing downstream reads untrusted. Not a server-side copy: the upload URL stays valid for `PRESIGN_TTL_S`, so the object could be replaced between the scan and a copy.
- Local dev: SeaweedFS has no S3 bucket notifications → `adapter/` turns filer events (Kafka,
  protobuf) into S3-shaped events so production finalizer code is unchanged.

## 3. Pipeline
- **Chained Kafka topics + transactional outbox + idempotent stages** (choreography). Considered
  Temporal/Step Functions: better for branching/fan-out (per-page OCR), not worth another
  stateful system for a linear flow yet. Hybrid (Kafka ingress → workflow per file) is the upgrade path.
- Status per version; conditional transitions; reconciler re-kicks stuck stages up to
  `MAX_STAGE_ATTEMPTS` then marks FAILED (so DLQ'd files never hang).
- Extraction in a resource-limited subprocess (prod: no-network gVisor/Firecracker container).

## 4. API & runtime
- FastAPI with **sync `def` endpoints** (thread pool) — chosen over asyncio: I/O is short and
  bounded, sync libs throughout, workers share services. Tune `API_THREADS` with `DB_POOL_MAX`.
- Timeouts everywhere; dependency timeouts → 503 + Retry-After.

## 5. Identity, tenancy, security
- **JWT** (JWKS/RS256 in prod; HS256 dev secret in compose); algorithms pinned. Dev header auth
  only with `AUTH_MODE=dev-headers`.
- **JIT-provisioned `tenants`/`users`** mirror (IdP stays source of truth); suspension/deactivation
  enforced per request with a 30 s cache.
- **Redis token-bucket rate limiting** (atomic Lua, Redis server time), per user and per tenant,
  per route group, scaled by tenant `rate_multiplier`; fails open by default.
- **Downloads from a separate origin** (`files-proxy` / CDN on a separate registrable domain)
  with `Content-Disposition: attachment`, nosniff, CSP sandbox.
- **Postgres access re-check on every search/ask result** (index lag can't leak deleted/revoked files).
- Quota as an O(1) counter on the tenant row.

## 6. Collaboration features
- **Versioning**: `files` (identity) + `file_versions` (per upload). Swap on INDEXED only,
  pointer only moves forward, `If-Match` for lost updates, restore copies bytes + chunks
  (skips scan/extract), retention via `keep_versions`.
- **Roles**: owner / editor (versions, restore, history) / viewer (read current). 404 vs 403 rule.
- **Sharing** within a tenant by email (recipient must have signed in once — SCIM would fix);
  ACL mirrored to ES via `files.acl` events that always apply the *current* ACL.
- **Audit log**: append-only table, tenant-admin read API, per-file activity, fail-closed for reads.
- **Filters & facets**: type/scope/owner/date; facets count files via cardinality aggs, each facet
  ignores its own selection.
- **Ask your documents**: retrieval through the same access-checked path; untrusted text fenced;
  citations validated; Claude via Messages API or extractive fallback; own rate-limit group.

## 7. Observability
- Dependency-free Prometheus metrics (API `/metrics`, workers `:9100`), Prometheus + alert rules
  in compose, JSON logs, trace ids from `X-Request-Id` propagated through outbox → Kafka → workers.

## 8. Admin console
- **Monorepo app** (`apps/admin-web`) rather than a separate repo: tightly coupled to the admin API;
  one PR can change endpoint + client + UI. Split later if a separate team owns it.
- **Next.js (App Router) + Auth.js v5**: server components and server actions call the API
  server-side, so access tokens never reach browser JS (BFF pattern; no CORS).
- **Two admin audiences**: tenant admins (own tenant, public API) vs platform operators
  (cross-tenant routes mounted only on an internal API instance).
- **Usage history in Postgres** (`tenant_usage_daily`), rolled up from the audit log + snapshots,
  not Prometheus (per-tenant labels = cardinality explosion; not a system of record).

## 9. End-user web app
- **Separate app from the admin console** (`apps/web`, :3001), with shared code in an npm workspace
  package (`packages/shared`) rather than copy-paste. Different audiences, auth scopes and
  release cadence. Both Next apps build from the repo root context.
- **Upload engine is framework-free TypeScript** (`UploadQueue`), so the state machine (retries,
  re-sign on 403, resume, conflicts) is unit-tested without a browser; React only subscribes.
- **Bytes bypass Next.js**: browser → storage on presigned POST/PUT. Next.js server actions only
  sign and complete. Storage CORS and the CSP `connect-src` must name the storage origin.
- **Hash first (Web Worker)**: the SHA-256 gives dedupe ("already uploaded" before sending a byte)
  and the server-side checksum check. Idempotency uses a separate per-item key, reused on retries.
- **Batched polling over SSE/websockets** for status: one `GET /v1/uploads?ids=` per tick with
  back-off. Simple, cacheable and stateless; push can come later.
- **`reason_code`** added to versions so UI messages don't parse English `reason` strings.
- **Cancel** is explicit (abort multipart + delete object + release quota) rather than waiting for
  the expiry sweep, so quota frees immediately.

## 10. Upload robustness fixes (from a code review)
- **Dedupe vs resume**: a pending version has no bytes yet, so it must never count as "already
  uploaded". Re-adding your own unfinished upload (same name + hash) resumes it; anything else
  pending is ignored (it expires on its own).
- **Login expiry pauses, never redirects**: a redirect from a server action navigates the page and
  destroys the in-memory File objects. Upload actions return `session_expired`, the queue pauses,
  and the user re-authenticates in a popup. Presigned storage URLs keep working meanwhile, so bytes
  in flight still land; only API calls wait.
- **OIDC refresh with dedupe**: the jwt callback runs twice per request (middleware + handler, the
  handler still seeing the old cookie) and uploads run in parallel. Refreshes are shared per refresh
  token and kept 60 s, because rotating refresh tokens trip reuse detection if presented twice.
- **Status polling covers every file** each tick, in batches of the API's 100-id limit.

## 11. Delayed retry topics instead of in-process backoff
- **Problem**: workers retried with sleeps (0.5 s → 8 s, about 15 s per message) while holding
  the partition, so one file whose dependency was down stalled every file behind it.
- **Choice**: a couple of sub-second in-process retries for blips, then hand off to shared
  delay tiers (`files.retry.30s|2m|10m`), then the DLQ. Shared tiers (with `source_topic` in the
  envelope) instead of per-stage ones: 3 topics instead of 18, and the retrier never runs handlers.
- **Retrier never sleeps on a head**: every message in a tier has the same delay, so a
  partition's head is always the next one due. If it isn't due yet, pause that partition and seek
  back (`Consumer.hold`), and keep polling the others. This also stays within max.poll.interval.
- **Ordering**: retries may overtake newer messages for the same file. That's acceptable because
  handlers already re-check Postgres state (conditional transitions, version checks).
- **Reconciler interplay**: the retry window must end before `STUCK_AFTER_S`, otherwise a stuck
  file gets a second, parallel chain. Enforced at startup. The DLQ → reconciler requeue path is
  unchanged.
- **Alternatives**: Kafka has no native delayed delivery. A DB-backed delay table would work but
  adds polling load on Postgres. An orchestrator (Temporal) is the bigger version of this, worth
  it only if workflows get much more branching.

## 12. Ops hardening (readiness, facets, fan-out, metrics/docs, per-IP limits)
- **Readiness fails only on instance-breaking dependencies.** Postgres is required by default.
  Elasticsearch, Kafka, storage and Redis report "degraded". A shared dependency failing readiness
  would pull every instance out of the load balancer: one broken feature becomes a full outage.
  Checks run in parallel with a timeout and are cached for 2 s; there's no error text, because
  the endpoint is public.
- **Facets recounted against Postgres**: buckets return up to N file ids (terms sub-aggregation),
  and the same visibility check as the results applies. Larger buckets are scaled from the sample
  and flagged approximate. The alternative, computing facets from the access-checked result set,
  would need extra full retrievals per facet (multi-select semantics), so it costs more.
- **Search fan-out on a bounded pool** rather than asyncio. The services are sync (thread pool
  endpoints), so a small executor gives the same latency win without an async rewrite. Bounded so
  a traffic spike queues rather than opening unbounded ES connections.
- **Metrics on an internal port, docs off by default**: secure defaults beat remembering to block
  paths at every edge.
- **Per-IP limits before auth, in the app and at the edge.** The edge (`limit_req`) is cheapest. The
  app guard also covers direct access and is the only place that knows about 401s. The BFF trap:
  web apps call the API from their own servers, so they forward the browser IP and are trusted
  proxies. Otherwise one user's expired tokens would lock out everyone using the web app.

## 13. Test parity, migrations, locks, multipart cleanup
- **One suite, two repositories**: the `c` fixture is parametrised over MemoryRepo and
  PostgresRepo, so every service test checks both, instead of a separate repository-only contract
  suite that would test less and drift. The temporary Postgres comes from TEST_DATABASE_URL (CI
  service container), local binaries, or testcontainers.
- **Own migration runner, not Alembic or Flyway**:
  - Alembic's value is SQLAlchemy models and autogenerate, and this codebase has no ORM, so it would
    only add SQLAlchemy as a dependency to run raw SQL files.
  - Flyway fits raw SQL well but adds a JVM image to the stack.
  - The runner is about 150 lines, keeps the existing file names, and does the essentials (history
    table, checksums, advisory lock, transactional files, baseline for initdb-created databases).
    It is tested against real Postgres.
  - Moving to Flyway later is mechanical: rename the files to `V{N}__name.sql` and baseline.
- **Locks generated in containers** (`make lock`) so contributors don't need uv installed. Builds
  refuse to run without locks rather than silently resolving fresh versions.
- **Multipart orphans, three layers**: abort on failure in the code path, a bucket lifecycle rule,
  and a housekeeping sweep (storage-agnostic, since SeaweedFS lifecycle support for this rule is
  uncertain). The sweep's age limit must exceed the pending TTL so resumable uploads survive.

## 14. Search pages and tenant routing
- **Offset cursor over a fixed window, not `search_after`**: results are RRF-fused from two
  lists, so there's no single sort key to resume from, and fused ranks shift with the depth
  fetched. Every page fuses the same 250 chunks and slices them, so one search's pages never
  repeat or skip results; the price is a cap on how deep a search goes, and a larger first
  query than before (250 instead of 5 × k). The cursor is opaque and bound to the query, mode,
  k and filters (a hash), so the encoding can change later without breaking clients.
- **Routing by tenant is opt-in** (`ES_ROUTE_BY_TENANT`): it only helps with many shards, and
  turning it on for an existing multi-shard index would duplicate and hide chunks, so it comes
  with a reindex procedure (README) and an index mapping that requires routing. Share and delete
  updates aren't routed (they go by file id and don't know the tenant); they stay correct.

## 15. OCR inside the extraction sandbox

- poppler (`pdftoppm`) and tesseract parse hostile PDFs and have long CVE histories; they ran
  in the extract worker, which holds the database, storage and JWT credentials. `SandboxedOcr`
  runs them in the same child as extraction (`extract_child`, one JSON request line + the bytes):
  clean environment, the same rlimits (inherited by the tools it starts), one page per call.
- Each page's timeout is capped to what's left of `OCR_BUDGET_S`, so OCR still fits inside
  `OCR_BUDGET_S + EXTRACT_TIMEOUT_S < STUCK_AFTER_S`. A page that crashes or times out is
  skipped (a `PermanentError` from the port), not the whole file: its text extraction succeeded.
- Still open (design review #1): no network in the sandbox, per-service credentials.

## 16. Credentials per service

- Every container got the same environment: the Postgres superuser, an Admin storage key, the
  JWT secret and the LLM key. One exploited parser in the extract worker would have meant
  forged tokens for any user and every tenant's data.
- Postgres: one `searchsvc_app` role for all services (migration 008), not one per service: they
  all need row access to the same tables, and the line worth drawing is DML vs DDL/owner. The
  role is created in the migration (NOLOGIN, so no password in the repo); logins are the
  deployment's job (`init-db-roles` in compose). The shared test suite connects as that role
  (`pgfixture.pg_app_dsn`), so a missing grant fails tests, not production.
- Storage: a key per service, scoped by bucket (SeaweedFS `Action:bucket`; prefixes aren't used,
  the extract worker can still overwrite clean objects, not just artifacts).
- `test_deploy_config.py` keeps compose honest: only `api`/`api-internal` hold `JWT_SECRET` and
  `ANTHROPIC_API_KEY`, no app service uses the Admin key.

## 17. Extraction in a container with no network

- The rlimit'd child kept a parser exploit away from the worker's credentials, not from the
  network (Postgres, Kafka, ES, Redis). Now `worker-extract` keeps the storage key and the
  Kafka consumer, and the `extractor` container (same image, `network_mode: none`, read-only,
  no capabilities, no environment) does the parsing, still in an rlimit'd child per request.
- Transport: a Unix socket on a shared volume (works with no network; a sidecar in a pod).
  Up to `--concurrency` sandboxes at once (default 1, a sidecar per worker). Workers sharing one
  beyond that get "busy" after one extraction's time limit (`ExtractorBusy`, retried via the
  retry tiers) instead of queueing unseen until their socket timeout and retrying in a loop.
- Failure split: a verdict about the file comes back as `{"error"}` → `PermanentError` (file
  marked failed); an unreachable or crashed extractor is an OSError/ValueError → retried.
- Found on the way: on a timeout, `subprocess.run` killed the Python child but then waited for
  its output pipes, which a still-running `pdftoppm`/`tesseract` held open. The child now runs
  in its own process group, killed as a whole.

## 18. Rebuilding the search index (`reindex`)

- The index is derived data, so it's rebuilt from the source of truth (Postgres: which version
  is current, its ACL; the artifacts: its chunks), not copied with ES `_reindex`: that needs the
  old index, and can't change the embedding model.
- Workers stopped during the rebuild, not dual writes or a catch-up pass: shares and deletes
  don't move `files.updated_at`, so a catch-up would miss them; with the workers stopped, nothing
  changes the index meanwhile, and their queued messages are idempotent and replayed after the
  swap. Cost: new uploads wait for the rebuild.
- The count check before the swap: fewer than written means lost writes; more means a re-run
  into an index with files deleted since. Either way the alias stays where it was.
- `chunk_documents` (pipeline.py) builds the documents for both the index stage and `reindex`,
  so a rebuilt index is identical to the one the pipeline wrote (a test compares them).

## 19. A real embedding model, as a service

- `EMBEDDER=hashing` hashed words: the "vector" half of hybrid search was a second keyword
  search. Options were in-process (torch in every API/index image, model memory per process,
  query embedding on API threads), a hosted embedding API (every document's text to a third
  party, per-token cost on every reindex), or our own service. Chosen: our own service, Hugging
  Face text-embeddings-inference on CPU, `intfloat/multilingual-e5-small` (multilingual: tenants'
  documents aren't all English; 384 dims, so the mapping didn't change; 512 tokens, room for a
  300-word chunk in most languages; MIT). Pinned image tag and model revision.
- e5 is asymmetric (`query: ` / `passage: `): the `Embedder` port got `kind`.
- Measured on the dev machine (6 cores): 32 chunks per request took 5.5 s, and a query arriving
  meanwhile waited ~5.3 s (the server runs one batch at a time); 8 chunks take ~1.1 s, queries
  wait ~1 s. So document batches of 8, and two limits: 60 s per batch, 2 s per query (then
  keyword-only). One 10 s limit for both would have stalled searches and retried whole files.
- A time budget per file (`EMBED_BUDGET_S`), like OCR's: nothing capped the chunks per file,
  and at ~7 chunks/s a 25 MB text file (~16k chunks) needs ~40 min: past STUCK_AFTER_S and
  Kafka's poll interval, it would be handed out again and start over, forever. Past the budget
  the rest is indexed without a vector (keyword search still finds it; ES kNN skips documents
  without one: checked against the stack). Reindex has no budget (offline: it embeds everything).
- The in-process `SentenceTransformerEmbedder` (and its `embeddings` extra: torch, CUDA wheels,
  transformers; 809 lines of `uv.lock`) was removed: never run, and a second copy of the prefix logic.
- The model is recorded in the index's `_meta`; `EmbeddingCheck` compares it with the configured
  one (re-read every minute, so a `reindex --swap` needs no restart). Mismatch: keyword-only
  search, `/readyz` embedder not ok, the index worker stops (startup, and per message via
  `EmbeddingMismatch`, a SystemExit: StageRunner neither retries nor commits it). Readiness also
  compares the service's own `model_id` (`/info`) with `EMBEDDING_MODEL`. An outage of the service: the
  keyword half answers alone. Both are counted (`searchsvc_search_vector_skipped_total`).

## 20. The reconciler tells a backlog from a lost message

- "Stuck for STUCK_AFTER_S" meant "lost": re-publish, count, and after MAX_STAGE_ATTEMPTS mark
  failed. With embedding at ~7 chunks/s, a folder drop queues ~45 min of indexing; in compose
  (4 x 300 s) everything waiting past ~20 min was marked failed, and the original message then
  found it failed and did nothing: good files lost for good.
- Signal: has the stage moved any file on (a later pipeline status, `updated_at` within
  STUCK_AFTER_S)? Postgres has that (`repo.progressed_past`, an index probe). Kafka consumer lag
  would be more exact but needs the partition of each key; the reconciler stays Kafka-free.
- In a backlog the file is still re-published, just not counted: a message that really was lost
  is recovered even while traffic never stops; behind the original, the copy is a no-op.
- Fixed the same day (found in the repo audit): "not counted in a backlog" also covered files whose
  message fails every time (bytes gone, clamd's size limit, an index write ES rejects): re-sent
  and dead-lettered forever, "processing" forever, quota never released. Now each dead letter
  counts (`StageRunner.on_dead_letter` → `Reconciler.count_dead_letter`), backlog or not: waiting
  files never reach the DLQ, so they still never fail. clamd's size refusal became a rejection
  (`too_large`), and cancel changes the database before it deletes bytes (it raced verification).
- Second audit, same day: `delete_version` had cancel's race (fixed the same way: conditional
  change first, 409 when it lost). Housekeeping jobs run independently (a failing audit purge had
  stopped usage rollups), and purges delete in batches under the statement timeout.
- Third audit: a 2 MB file without whitespace is one chunk; ES refused to highlight it (400, checked
  on the stack), failing every search that found it: highlight `max_analyzed_offset`. Also: LLM
  4xx answer 503 (counted, logged) instead of a bare 500; the IP guard got its own thread limiter.
- Fourth audit: a dead version releases its quota but its bytes stayed until the file was deleted:
  uploads that fail on purpose were free, unlimited storage. Failing a version now queues the
  existing version-scope deletion (stage `_fail`, the reconciler's "stuck"); the quarantine keeps
  rejected bytes 30 days (bucket lifecycle). PDFs over the page limit (`max_pages`) are counted before extraction.

## 21. Direction: a content platform (DAM, generation, orchestration) (not built; recorded 2026-11-03)

A direction, not a rule: nothing changes until the work starts (YAGNI). Open decisions are in
`docs/STATUS.md` ("Decisions before the platform work").

- **Features vs products.** Features that extend an existing area stay in it (the folder ruling in CLAUDE.md).
  A new product raises a different question: inside this service, or next to it? The deciding line is trust, not
  topic: **generating** content and **orchestrating** campaigns are areas inside; **publishing to external
  channels** (CMS, social, ads) is outbound API calls through adapters, also inside; **serving content publicly**
  (hosted sites, public asset URLs, custom domains) is a separate deployable, because it breaks invariant 7
  (user files only ever downloaded as attachments from a separate origin): never the same service, credentials
  and origins as private storage. That service reads through the core's public API and events, never its database.
- **Shape: a modular monolith.** This repo becomes the platform core. Once DAM is the committed direction, the core
  itself splits into areas (step 2 below; it overrides the "core stays flat" ruling then): ingest, catalog (assets,
  metadata, taxonomies), renditions, search, rights (licences, expiry), generation, workflow, publishing,
  tenancy/identity, usage. Each keeps the layers inside, owns its tables, and talks to others through events; today's
  `messages.py` becomes a versioned event contract per area. Not microservices up front: unproven boundaries cost
  more split than together, and a second copy of upload, storage or access would be the costliest duplication.
- **What carries over unchanged:** the invariants (conditional transitions with the outbox in one transaction,
  consumers safe to run twice, retry tiers and the reconciler, Postgres as the access authority, scan before read,
  `current_version` only forward, audit). They matter more once content is generated and published in tenants' names.
- **DAM foundations:** an asset-type registry (each type declares its sniffing, validation, extraction, renditions
  and metadata) instead of `mime ==` checks in the stages; renditions (thumbnail, preview, proxy video) as records
  with their own status, key and lifecycle; structured per-tenant metadata (EXIF/XMP/IPTC, custom fields,
  controlled vocabularies) and index fields to match; independent steps after the scan in parallel (a tree, not a
  chain), with a "partially ready" version state; large media streamed, not loaded whole, in separate worker pools
  with their own limits.
- **Generation:** behind ports like the LLM port, as async jobs through the outbox (never in a request; the
  `ASK_MAX_CONCURRENT` lesson applies more); inputs (brand kits, templates, source assets) fenced as untrusted;
  provenance per generated asset (model, prompt, sources, user; C2PA content credentials); review states (draft,
  in review, approved, rejected); usage metering, since cost differs per tenant.
- **Orchestration:** today's pipeline is choreography (each stage reacts to the last), right for a fixed chain. A
  campaign (generate, wait days for review, approve, publish to channels, retry one) needs workflow state: start
  with a Postgres state machine (a workflow table, transitions with outbox messages, timers via the reconciler or
  retry tiers); move to Temporal once long-running, branching workflows with human steps multiply.
- **Publishing:** channel connectors as adapters, each with its own rate limits, retries and idempotency keys for
  outside calls; webhooks and API keys become needed.
- **SQL:** keep the existing repositories in raw SQL (explicit transactions, conditional transitions, `SKIP
  LOCKED`). New areas with dynamic queries (metadata filters, admin listings) may use SQLAlchemy Core (not the ORM:
  its unit of work and session state fight the explicit one-transition-one-transaction style), inside the Postgres
  adapters only; if adopted, Alembic replaces the migration runner at the same time (never two migration tools).
  Note the SQL-injection guard (psycopg literal SQL + ty, CLAUDE.md security class 7) must then cover Core too.
- **Testing at that scale:** invariant 9 (memory repos mirror Postgres) costs more than any SQL choice once areas
  and dynamic queries multiply; testing new areas' repositories against real Postgres only (the temporary-database
  fixture exists) is the recommended option. Open decision.
- **Order:** (1) rename (the name is in the package, `SEARCHSVC_*` env vars, `searchsvc_*` metrics, Kafka groups
  `searchsvc-*` whose offsets a rename loses, the npm scope, the compose project, alert rules: cheap now, costly
  with production traffic); (2) split the core into areas; (3) asset types and renditions; (4) generation as async
  jobs with review; (5) orchestration; (6) publishing connectors; the public-serving deployable when needed.

## 22. One module ends a version (2026-11-04)

- **Why:** eleven places in four modules ended a version (rejected, failed, expired, deleted, pruned, a whole-file
  delete, a purge), and each decided the cleanup itself, three ways: a deletion message in the transaction, a
  storage call after it, a quarantine copy before it. The rule "a dead version's bytes don't outlive it"
  (invariant 6) broke once already (the fourth audit), and `Finalizer._reject` still had a crash window: status
  changed, then the bytes deleted, so a crash in between kept a rejected upload's bytes forever, outside the quota.
- **Decision:** `searchsvc/ending.py` (`end_version`, `end_file`) owns every ending. The cleanup is always a
  deletion message in the ending's own transaction; nothing touches storage at the moment of ending. The one
  exception is content rejected after verification (the scan's verdict): it moves to the quarantine before the
  transition (kept for inspection, expired after 30 days), decided by the status the version leaves, not by a
  flag. A later delete or purge removes that copy too: a delete takes the user's data everywhere.
- **Cost, accepted:** cleanup is asynchronous now. A cancelled, expired or rejected multipart upload frees its
  parts when the deleter runs (seconds), not at once; `cancel` and `delete_version` lost their direct storage
  calls (speed-ups the deleter repeated anyway).
- **Rejected:** a class wired through bootstrap (no state of its own, four constructors and their fixtures to
  change); a `quarantine` flag (the status left already says it); keeping the quarantine move in the scan stage
  ("rejected" would be decided in two modules again).

## 23. An outage never fails a file (2026-11-05)

- **Why:** the reconciler can't tell a stage whose dependency is down from lost messages (20): with
  nothing moving past a stage for `STUCK_AFTER_S` it counts an attempt per waiting file, and dead
  letters count too, so an outage of about an hour failed every file waiting behind it and removed
  its bytes. The runbook's answer was to stop the reconciler by hand.
- **Decision (with the user):** files wait out an outage, however long, and resume on their own.
  The stage's own workers tell an outage apart: on a transient failure, a worker pings its
  dependencies (scan: storage, ClamAV; extract: storage, the extractor; index: storage,
  Elasticsearch) and, while one doesn't answer, keeps a flag in `stage_outages` (one row per stage,
  the earliest start kept, refreshed on every failed ping, cleared by the worker that set it on its
  next success). The reconciler checks Kafka itself. Neither the reconciler nor the dead-letter
  counter counts attempts for a stage with a fresh flag, or while Kafka is down. A file that fails
  every time while its dependencies answer still ends failed (invariant 2).
- **Why the workers, not the reconciler:** they hold the dependencies' connections and credentials
  already; the reconciler would need every stage's keys and the extractor's socket (invariant 7b).
  A guess without pings ("several files failed, none succeeded") can't tell two files that fail
  every time from an outage.
- **A stale flag expires** after 5 minutes without a refresh: if a stage's workers are all gone,
  nobody refreshes it, and counting resumes (a dead worker is the reconciler's main case).
- **Visible:** an alert when a stage stops moving while files wait in it; files waiting longer
  than `STUCK_AFTER_S` show "taking longer than usual: it will continue on its own".
- **Cost, accepted:** during an outage, waiting files hold quota and show as processing for as long
  as it lasts.

## 24. The outage flag's freshness follows STUCK_AFTER_S (2026-11-05, changes 23)

- **Changed:** 23's fixed 5-minute freshness window becomes `2 x STUCK_AFTER_S` (30 min by default).
- **Why (code review):** during an outage only failing messages refresh the flag. A waiting file's
  message fails when the reconciler re-sends it, through its retry tiers, then dead-letters; the next
  re-send comes `STUCK_AFTER_S` after the last. With short tiers or a long `STUCK_AFTER_S` that quiet gap
  outlasted 5 minutes: the flag went stale mid-outage, counting resumed and files failed. Re-sends come once
  per `STUCK_AFTER_S` plus the reconciler's interval, so twice `STUCK_AFTER_S` outlasts the gap while the
  interval stays below `STUCK_AFTER_S` (compose: 15 s); no new setting.
- **Cost:** if every worker of a stage dies, counting resumes after 30 minutes instead of 5 (it only
  delays failing files that are truly stuck).

## 25. Two gaps found reviewing the outage work (2026-11-05)

- **A lost storage event past an upload's deadline still verifies.** `Finalizer.finalize` looks in storage
  before the deadline: bytes that arrived are verified like any upload (accepted, or rejected on a size or
  checksum mismatch), deadline or not; only an upload whose bytes never arrived expires. Why: a lost event
  (a Kafka outage) must not turn a finished upload into an expired one, and the deadline exists to free
  *abandoned* uploads. Cost: one storage check per expired upload; during a storage outage, expiry waits.
- **"Progress past a stage" means a status change.** `file_versions.status_changed_at` (migration 010) is set
  only when a status really changes, never by the reconciler's same-status re-sends, which made a stalled
  stage look busy. Not backfilled: an empty value falls back to `updated_at`. Rollout caveat (migration 010's
  comment overstates it, and an applied migration can't be edited): while old and new code both run, old code
  changing the status of a row the new code already stamped leaves a stale value, so progress can be missed
  until the rollout ends: a brief chance of a false `StageStalled`.

## 26. Platform decisions (2026-11-05, settles 21's open questions)

Decided with the user, one question at a time:

- **Committed, in steps.** The rename happens now (it gets dearer with every deploy); the core splits into areas
  only when the first product feature needs it (YAGNI).
- **The name.** "Giodat" is the platform; search becomes one area inside it. The package becomes `giodat`
  (`python -m giodat`, `@giodat/shared`, `giodat_*` metrics); when the areas split, search moves to
  `giodat/search/`. Renamed in two layers: the code now; the stateful names once, when the platform goes public.
  Stateful means something outside the code holds the name: the Postgres role and login (an applied migration
  created them), Kafka consumer groups (their offsets) and the alert matching them, the OIDC client ids and the
  access tokens' audience `searchsvc` (registered at the IdP), the dev JWT issuer/audience (the API and the web apps
  that sign dev tokens must agree on them), the migration lock key (old and new runners must take the same lock), the
  browser's IndexedDB name (resumable uploads) and sign-in message/channel (open tabs and their popups), and the
  compose project (its volumes; it follows the directory name). Facts at the time: free on
  PyPI and npm (incl. the `@giodat` scope), the GitHub user `giodat` taken (dormant since 2020; an org such as
  `giodat-hq` is free), the .com/.io/.dev/.app domains without DNS; trademarks and domain registration are the
  user's to check before going public.
- **Tests for new areas:** their repositories are tested against Postgres only (the temporary-database fixture);
  the core keeps its memory twins (invariant 9 applies to the core). A twin can be added later if one is needed.
- **SQL for new areas:** hand-written SQL by default; SQLAlchemy Core (not the ORM) where a query is dynamic,
  inside that area's Postgres adapter, adopted with the first such query. Migrations stay plain SQL files with
  today's runner (no Alembic: never two migration tools). Security class 7 then also covers Core (values always
  bound, no `text()` with values).
- **Tenants and identity are shared** across products: one customer, one login, one quota, one audit log.
  Identity becomes a platform area every other area uses.
- **One owner per asset.** The files area (later "assets" or the catalog) owns an asset's record, versions,
  metadata and bytes' lifecycle; search's index, renditions and generated content derive from it through events
  and its public methods. Why: quota, endings (`ending.py`) and `current_version` join record and bytes in one
  transaction. Renditions get their own records, owned by the asset's area. Whether "asset" replaces the
  glossary's "file" is decided with the first DAM spec.

## 27. The stateful names renamed now, not when public (2026-11-05)

26 kept the stateful names until the platform goes public, to avoid renaming them twice should the name change.
Revisited the same day, with the user: their cost stays near zero until the first production deploy (no data
worth keeping, no Kafka offsets, no real IdP registrations, the dev stack freshly rebuilt under rootless
Docker), and even a second rename stays that cheap until then; waiting would move the rename to its dearest
moment. So: the Kafka groups are `giodat-*` (and the lag alert), the dev JWT issuer/audience `giodat-dev` /
`giodat`, the mock IdP's client ids `giodat-web` / `giodat-admin` / `giodat-operator` and audience `giodat`, the
browser's IndexedDB `giodat-uploads` and sign-in message/channel, the services' login `giodat` in the role
`giodat_app`, the compose project `giodat-dev`. The trademark and domain checks still come before going public.

- **The role is created, not renamed** (migration 011): roles are per cluster while migrations run per database,
  and 008 (applied, so unchangeable) creates `searchsvc_app` in every new database, so a rename collides in the
  second one. 011 creates `giodat_app` with exactly 008's grants; logins move to it; `searchsvc_app` is dropped in a
  later release (expand now, contract later: a running release may still log in through it).
- **Kept:** the migration lock key (a number, `0x5EA2C5`, without the name in it; a new key would let an old and a
  new migration runner run at once), the database name `search` (the search area's database).
- **Correction to 26:** the compose project never followed the directory name; `docker-compose.yml` names it
  (`search-dev` until now).
- The tests that pinned the old names (`test_deploy_config.py`) pin the new ones: a real IdP will have them
  registered, and Kafka keeps offsets by group name.

## 28. On Kubernetes the extractor is its own pod, not a sidecar (2026-11-06)

17 planned "a sidecar per extract worker" for production. Checked against Kubernetes, with the user: a pod's
containers share one network namespace and a NetworkPolicy applies to the whole pod, so a sidecar would reach what
`worker-extract` reaches (Kafka, storage, whatever its policy allows): weaker than compose's `network_mode: none`,
the point of 17 and invariant 7. Decided: the extractor runs in **its own pod** with a NetworkPolicy of no egress at
all and ingress only from extract workers on one port: it can't open any connection, the Kubernetes form of "no
network". The transport there is TCP instead of the Unix socket; compose keeps the socket (an extractor-protocol
change, so both are served and the switch is compatible). The rlimit'd child per request, read-only filesystem, no
capabilities, no environment and gVisor (`runsc`, per pod) carry over; "busy" answers and `--concurrency` work as
before (one extractor Deployment can serve several workers, like `--scale worker-extract=N` in compose).

Rejected: a sidecar whose children enter an empty network namespace (needs privileges or unprivileged user
namespaces, often blocked: not portable); a sidecar accepting the weaker isolation.

Built 2026-11-06 (`69c3789`): `EXTRACT_SOCKET` / `--socket` take `tcp://host:port`; the policy was proven in the
minikube sandbox (`deploy/k8s/README.md`).

## 29. The old role dropped without ever failing a migration (2026-11-06)

27's contract step, migration 012: every login uses `giodat_app` (compose, the k8s sandbox; nothing in production),
so `searchsvc_app` loses its rights (`DROP OWNED BY`) and then goes (`DROP ROLE`). Roles are per cluster,
privileges per database, and 008 (applied) recreates the role in every new database: so 012 cleans its own
database and drops the role only when no other database still grants it anything. It **never fails a migration**:
another database still granting it rights, or a migrate user without the privilege, leaves a notice (README tells
the DBA what to run). A failed `migrate` blocks a deploy; a leftover role without rights here costs nothing.

Known limit, decided 2026-11-12 (serialised across the cluster: 52): the migrate
lock is per database, so two databases of one cluster migrating at the same
moment could see one drop the role between the other's 008 check and its grants; that run fails and a rerun
passes. Only parallel test runs could do it today (none run in parallel).

## 30. A local model for ask, isolated like the extractor (2026-11-07)

With the user: `ask` can be answered by a local model through Ollama (`LLM_BACKEND=ollama`), opt-in through
`docker-compose.ollama.yml`, so ask works without a Claude key or for practice. The adapter implements the same LLM
port and sends the same system prompt and fenced sources, so the citation checks hold whichever model answers; every
failure (down, slow, the model not pulled) is `LLMUnavailable`, a 503 with Retry-After, never a 500.

- **Ollama runs in its own container**, on a network only `api` and `api-internal` join, `internal` (no route
  out): only the services that ask can reach it, and the model server can't reach the internet. Under rootless
  Docker containers can't reach the host's loopback anyway, and opening that up would expose every host service
  to every container (CI's job containers included).
- **The model is copied, never downloaded twice:** pulled once on the host (resumable on this network), then
  `make ollama-seed` copies just that model's manifest and blobs into the container's volume.
- **Sized to the machine:** a 3-4B model on this CPU answers one question at a time (`ASK_MAX_CONCURRENT=1`, the next
  asker gets 503 busy at once), from 3 passages (`ASK_MAX_CHUNKS=3`), within 90 s (`LLM_TIMEOUT_S`; measured 23-39 s
  per answer idle, 63 s while CI built). `mistral` 7B was too slow here (2 tokens/s); the user chose
  `ministral-3:3b` (Mistral's small model) over `qwen2.5:1.5b`.

## 31. A busy or failing model degrades ask to quoting the passages (2026-11-07)

With the user ("degrade, don't fail"): a small local model answers one question at a time, so busy answers became
common; an error helps nobody when the passages are already retrieved. `AskService` gets a `fallback` (the
extractive quoting, injected by bootstrap; none when that is already the backend): a full answer slot or an
`LLMUnavailable` from the model answers with the most relevant passages and their citations, marked
`"degraded": "busy" | "unavailable"`, counted (`giodat_ask_requests_total{outcome="fallback_busy|fallback_unavailable"}`)
and logged as a warning; the web app says so. Citations are validated as for any answer. Without a fallback the old
503 (with Retry-After) stays. GLOSSARY "Answer" says what such an answer is (the user agreed the wording). The API
response gains an optional field (expand: older clients ignore it).

## 32. Terraform owns the platform, Kustomize the app (2026-11-11)

With the user, to imitate production on a local cluster: a 3-node kind cluster (`deploy/terraform/kind.yaml`,
chosen over minikube for its multi-node, disposable clusters) and Terraform (`deploy/terraform/`) for the platform
layer: the namespace, the credentials (from `TF_VAR_*`, never in git; the state holds them, so it's ignored too), the
ingress controller from its official chart. The app stays in Kustomize (`deploy/k8s/base`), applied by Terraform
through the `kbst/kustomization` provider via an overlay (`deploy/k8s/overlays/kind`) that deletes what Terraform
owns: one description of the app, not a second copy in HCL to keep in step. The ingress controller is Traefik:
ingress-nginx (minikube's add-on) was retired upstream in March 2026, and Traefik reads our Ingress unchanged but for
the class. Not yet: the shared services through operators (Elasticsearch through ECK first, then Postgres, Kafka),
one practice step each; remote state. The storage keys moved to Terraform too (the user's call): it reads who may do
what from the committed `seaweedfs/s3.json` (compose's file: one source of truth for the permissions) and puts each
secret key from `TF_VAR_storage_secret_keys` in; the access keys are ids and stay.
The cluster is made with the kind CLI, not Terraform: in production an infra layer (EKS etc.) would make it, and only
the providers' block would change.

## 33. Elasticsearch through ECK, security on, one user per job (2026-11-11)

With the user: Elasticsearch ran with security off everywhere, so any process that could reach it read every
tenant's chunks; Postgres's access re-check (invariant 3) protects the app's answers, not the index. On the kind lab
the ECK operator now runs it (Terraform, Elastic's charts) with security on, and each job has its own user limited
to the chunk indices (invariant 7b): search for the APIs, index, acl and deleter for those workers, admin for index
setup and `reindex`. The app gained `ES_USERNAME`/`ES_PASSWORD` (empty: no auth, so compose is unchanged), and one
place builds every Elasticsearch client (`Container.elastic_index`) so a reindex target can't miss them. Separate
settings rather than credentials in `ES_URL`: URLs end up in error messages. HTTP TLS followed the same day: ECK's
own CA signs the certificate (it also names our `elasticsearch` Service), the pods mount the CA and `ES_CA_CERT`
points the client at it (checked at start; verification is never switched off). Compose has security on as well
(plain HTTP, dev passwords): `init-es` creates the roles from `es/roles.json`, the file Terraform reads too, and the
users; one definition of who may do what.

## 34. Postgres through CloudNativePG on the kind lab (2026-11-11)

With the user (the agreed operators, one at a time): a primary and a streaming replica, promoted by the operator,
instead of one StatefulSet. The overlay makes the `postgres` Service a name for CNPG's `giodat-pg-rw` (a DNS alias for a Service whose stable IP always leads to the primary), so
connection strings stay; `migrate` keeps running as the owner (CNPG's superuser access: migration 011 creates
`giodat_app`), the services keep their own login. The lab's database started over (stack-test data; the user
agreed) rather than a dump and restore. Learned: a graceful delete of the primary waits for its clients up to
`smartShutdownTimeout` (180 s) before the replica takes over; a crash fails over in about 20 s. Backups next.

## 35. Kafka through Strimzi on the kind lab (2026-11-11)

With the user (the last of the agreed operators for now): Strimzi runs Kafka 4.2.1 as one KRaft node, compose's
shape. Its custom resources live in a small chart in the repo (`deploy/terraform/charts/kafka`) that Terraform
installs with `helm_release`, because `kubernetes_manifest` needs the CRDs at plan time, before the operator exists.
As with Postgres (whose Service now names CNPG's `giodat-pg-rw`, after the review: a DNS alias for a stable Service IP rather than the pod's
own through DNS), the overlay makes `kafka` a name for Strimzi's bootstrap Service, so the app's settings stay. Kafka
4 dropped old protocol versions; our clients (librdkafka 2.x, the 3.8 CLI in init-topics) are new enough. Not yet:
users and TLS on Kafka, topics as `KafkaTopic`, three brokers.

## 36. Identity changes reach every API process at once (2026-11-11)

Design review item 7 (a), the user's order. Each API process caches identities for `IDENTITY_CACHE_TTL_S` (30 s),
so a tenant suspended through the operator console (`api-internal`) kept working on the public `api` for up to that
long. `IdentityService.invalidate` now also broadcasts the change (port `Invalidations`; Redis pub/sub, the Redis the
rate limits use, else none), and every process drops it from its cache. Degrade, don't fail: a failed publish is
counted (`giodat_identity_broadcast_failed_total`) and logged and never fails the change; a subscriber that loses
Redis retries (it pings when idle and times out on a silent socket, so a dead connection can't hang it), and on
every (re)connect drops its whole cache, since it may have missed messages; a lookup that an invalidation overtook
while it was reading isn't cached; the TTL still
bounds what a lost message leaves. Pub/sub, not a stream: a message is only useful to processes running now (a new
one starts with an empty cache). Proven by a stack test: a suspension through `api-internal` refused by the public
`api` within seconds (it failed on the old image).

## 37. Purging a user is a job for the deleter (2026-11-11)

Design review item 7 (c); the user chose the reply and the worker. The purge ran inside the request, so a user with
thousands of files could time it out. Now the request queues a purge job (an outbox message on the deleter's topic,
a kind of its own, as `s3-events` carries finalize requests besides storage events), deactivates the user at once
and answers `202` `{user_id, status: "purging"}`; the counts move to the audit log (`admin.user_purge_done`, written
when the job finishes), where admins already look. The job runs in the deleter worker (no new deployment or
credentials): up to 200 files per message, then the received shares, the rest re-queued, so no message runs past
its time budget. The job is queued before the deactivation, and also deactivates: a request that dies in between
still ends purged. Idempotent in its effects (ended files and revoked shares aren't listed again); the counts are best effort: a
step that crashes between ending files and re-queuing comes back with the old counts (low), and a redelivered last
step may write the final audit entry twice. Contract order: the deleter must understand the job before the API
sends it (deploy the workers first; an older deleter dead-letters it and the user stays deactivated, not purged:
purge again after the rollout).

## 38. The web apps' token refreshes shared through Redis (2026-11-11)

Design review item 7 (b), the user's order. An IdP that rotates refresh tokens may end the session when one is
presented twice, so refreshes were shared per process and several instances of a web app needed sticky sessions.
Now `refresherFromEnv` shares them through Redis when the app has `REDIS_URL` (and `AUTH_SECRET`): one instance
claims the refresh (`SET NX PX`, its value a random owner id), the others poll for its result, which is kept 60 s for
callers still holding the old token. The claim outlives the refresh (two request timeouts) and the reuse window: it
is released (compare-and-delete, only by its owner) once the result is stored, or at once if the IdP never got the
token; if the result can't be stored, it stays, so nobody presents the rotated-away token (waiters time out with a
retryable error instead of an `invalid_grant` that would sign the user out). Redis holds tokens that could act as
the user, so what it stores is encrypted (AES-GCM, the key it's stored under as associated data, so a copy under
another key doesn't open) with a key derived from the app's own `AUTH_SECRET` (HKDF), and its keys are HMACs of the
refresh token: reading Redis reveals no token and can't confirm one; another app's entries don't open. Accepted: a
claimer that crashes mid-refresh leaves its claim until it expires (about 80 s); meanwhile that user's requests on
other instances wait up to 22 s each and get a retryable error, pages keep working on the old access token; giving up
sooner would risk presenting a token the IDP may have rotated. Degrade, don't fail: a store error falls back to this process alone (a warning), as before; sticky
sessions remain the fallback for that case. The client is node-redis's core (`@redis/client`), one connection per
process, failing fast while Redis is down (no offline queue).

## 39. CI jobs run on a disposable VM, never a developer's machine (2026-11-11)

With the user, before others open pull requests: `e2e.yml` ran in host mode on the dev VM (the developer's user,
their Docker, borrowing the dev stack), and `ci.yml` in containers on the dev VM's Docker, so a pull request's code
ran on the developer's machine. The standard shape instead: a separate runner VM (`deploy/ci-runner`) built from a
cloud-init file with every download pinned by checksum, offering both workflows' labels (`e2e-vm` on the VM,
`ubuntu-latest` in a container); it registers for one job (`--ephemeral`), deletes the registration token before the
job runs, powers off when done, and the host's loop restores the clean snapshot before the next. A job can't steal a
secret (none are left), can't leave something for the next job, and reaches only Gitea and the internet. `e2e.yml`
runs its own stack (project `giodat-ci`) and removes it. Chosen over Docker-in-Docker on the dev VM (the user's call):
a VM boundary, and the stack's own Docker without nesting. Written but not built or tested yet, at the user's
request; a static test keeps the workflows on the runner's labels and every download checksummed.

## 40. Postgres backups on the kind lab, proven by a restore (2026-11-11)

With the user (design review item 8 named backups and recovery undesigned). CloudNativePG archives the WAL
continuously and takes a daily base backup from the replica into the object store, with its own storage identity
limited to that bucket (Terraform appends it to the app's identities: `seaweedfs/s3.json` stays the app's, compose
takes no backups). First the built-in method; the same day the Barman Cloud plugin (CNPG removes the built-in one in 1.31), with
cert-manager for its TLS: the same bucket and layout, so the earlier archive stayed usable, proven by a new drill. A backup counts only once restored:
the drill restores into a new cluster and compares it with the live one. It found the first base backup useless:
its starting WAL segment was lost while archiving began in the same apply that created the bucket and its identity.
So the rule is a fresh base backup once archiving works, then the drill. Deletion and retention (security class
9): what a delete or a purge removes stays in the backups and the WAL for their retention (7 days), restorable; that
window is the retention setting, documented with it. The bucket is in the cluster's own
SeaweedFS (practice); production backs up outside the cluster's failure domain.

## 41. Kafka: a login per service, least-privilege ACLs, SeaweedFS's narrow exception (2026-11-11)

With the user (their choices: the kind lab first, compose next; SeaweedFS on a restricted open port). Anything that
reached Kafka could read every file event and write any stage topic. Now every client logs in as its own user (SCRAM
over TLS; `KAFKA_SECURITY_PROTOCOL`/`USERNAME`/`PASSWORD`/`CA_CERT`, plaintext by default so compose is unchanged) and
its ACLs allow only its topics and consumer group: a stage worker reads its topic and writes the retry and dead-letter
topics, the relay writes the stage topics, the APIs and the reconciler only log in. `kafka/access.json` holds who may
do what, the one definition (Strimzi's `KafkaUser`s now, compose next); topics are `KafkaTopic` resources. SeaweedFS
can't log in, so it has a listener of its own, reachable only from its pod, where the anonymous user may only write its
one topic: a narrow, documented exception rather than rewriting the adapter to read the filer itself (the user's
call). Two things the cluster taught: Strimzi's user operator deletes ACLs of principals without a `KafkaUser` (so it
must ignore ANONYMOUS), and an idempotent producer needs write rights just to start (so a process that only pings
makes no producer). What the ACLs don't stop: every stage worker may write every retry tier and the retrier forwards
to any stage, so a compromised worker can still put messages into other stages (each handler re-reads Postgres and
checks the state, invariant 2). Passwords are generated by Strimzi into Secrets in the cluster, not `TF_VAR_*`: they never leave
it. Compose followed the same day from the same file: `kafka-setup` (`deploy/kafka_setup.py`, the app image's Kafka
client) creates the topics, the SCRAM users with compose's dev passwords and the ACLs as `admin`; the broker's own
listeners (controller, inter-broker) log in as `admin` with SASL PLAIN, never anonymously, since the anonymous principal
on SeaweedFS's port must not be a superuser. Compose has no network policy, so on its 9092 only the ACL guards.

## 42. Credentials in a secret manager: OpenBao, the External Secrets Operator, Reloader (2026-11-11)

With the user, to imitate production. The kind lab's Terraform state held every credential in plain text (and the
shell's umask left it readable by every local user); write-only attributes would have kept them out of the state, but
the user chose the production pattern: Terraform holds no secret at all. OpenBao (Vault's open-source fork) runs
outside both the cluster and the dev stack (`deploy/openbao`: TLS from the lab's CA, raft storage, a config-declared
audit log, which OpenBao requires so a token holder can't redirect it) and holds every value in a versioned store.
The External Secrets Operator logs in with its own service account (Kubernetes auth; OpenBao reviews the token with the
cluster's API; read-only policy on `giodat/*`) and makes each Kubernetes Secret, composite ones by template; Reloader
restarts the workloads whose Secret changed. Terraform sets up that plumbing (the Vault provider speaks to OpenBao) and
its old Secret resources were handed over with `removed { destroy = false }`, the values imported from the old file,
so nothing in Postgres or SeaweedFS changed and nothing went down. Rotation is a change in OpenBao alone, proven with
the Elasticsearch search user (6 s to the Secret, 12 s to running pods, the old password refused). Lab shortcuts, said
plainly: one unseal key on disk (production: auto-unseal by a KMS or HSM), the root token in use (production: revoked;
people through the IdP, Terraform with its own role); a later step if wanted. Kafka's passwords stay Strimzi's.

## 43. Terraform's state in an S3 bucket of its own (2026-11-11)

With the user, after 42 took every credential out of the state. A local `terraform.tfstate` lives on one machine,
has no history and no lock: two runs at once corrupt it, a bad apply can't be undone. Production keeps it in a
versioned, locked cloud bucket; the lab imitates that with its own SeaweedFS (`deploy/tfstate`), outside the cluster
(the state describes it: it can't live inside it) and outside compose (its lifecycle is the dev stack's, `make down`
removes its volumes). The S3 backend's lock file (`use_lockfile`, S3 conditional writes) replaces DynamoDB; SeaweedFS
4.50 supports it, versioning and per-bucket keys (each checked before the move). HTTPS with its own certificate on
127.0.0.1; an admin key only for setup and a Terraform key for the bucket. Its limit, said plainly: SeaweedFS has no
action finer than Write, so Terraform's key can switch versioning off (on AWS a bucket policy forbids it); setup.sh
re-enables and checks it. Moved with `terraform init -migrate-state`: 23 resources, the plan unchanged.

## 44. Redis on kind: Valkey through its chart, with a password (2026-11-11)

The user's choice. Redis held no password in the lab, so anything in the namespace could read the OIDC refresh
cache (sealed, but its keys and timing) and reset rate limits. No free Redis chart is left (Bitnami's images became
paid in 2025); Valkey, the open-source fork the clouds now run as managed Redis, has an official chart. Compose keeps
`redis:7`: the same protocol, so the app is unchanged (a different engine than the lab, accepted). The password is
OpenBao's like the rest; the clients get it in `REDIS_URL` from their own Secret (`redis-url`), Valkey from
`redis-auth`, so no pod gets the bare password it doesn't need. Named `valkey`, not `redis`: a Helm Service with the
base's name would have collided with it during the switch.

## 45. SeaweedFS on kind: the official chart, one of each (2026-11-11)

The user's choice: the chart's layout (master, volume server, filer, S3 gateway as separate pods) as it's run, one
replica each (the replicated layout needs more nodes and memory than the lab has). The app is unchanged: `seaweedfs`
is a name for the gateway, like `postgres` and `kafka`. The chart's defaults were not taken as they come: its
ClusterRole lets the pods create and delete pods in every namespace (for a disk-resize job), on the service that
stores hostile uploads; off, with the job, and no API token in the pods. Contracts changed in two steps (expand, then
contract, CLAUDE.md): the identities Secret carried both keys and Kafka's filer listener admitted both pods until the
old pod was gone. Data moved at the S3 level (the stores' on-disk layouts differ): copied and verified by SHA-256 while
the old store served, then the switch; the copy's "object created" events for `uploads-untrusted` were harmless, the
finalizer being idempotent (invariant 2). WAL archived between the copy and the switch went only to the old store, so
a fresh base backup and the restore drill followed. The old store's volume was deleted after the checks (the user's
OK). The chart also sets no security context; the pods run as the image's own user with RuntimeDefault seccomp, no
privilege escalation and no capabilities (as the base's pods did).

## 46. The audit log in monthly partitions (2026-11-11)

From the design review (item 4), done for practice before load needs it, with the user. Every search, question,
download and upload writes an audit row, kept ~13 months: at real traffic the biggest table, and retention's
row-by-row DELETEs bloat it and its indexes. Now range partitions by calendar month (UTC) of `created_at`; retention
drops whole months. Partition DDL isn't the app role's (invariant 7b): the owner defines two SECURITY DEFINER functions
(fixed search_path, a 2 s lock_timeout so queued DDL never holds up the fail-closed audit inserts), the only ones
`giodat_app` may call; this grants nothing new, the role could already delete expired rows. A DEFAULT partition takes
a row whose month doesn't exist yet, so a missed housekeeping run can't fail an audit write; making the month moves
those rows in. Inserts and queries are unchanged, so the running release works on the new schema (invariant 16); the
memory store has no partitions and answers the same. The migration copies the rows in its transaction (fine at this
size; at production size: attach the old table as one partition and move it month by month). Not done: keeping
search/question events apart from security events (the review's option): same retention today, no reason yet. Fixed
by 014 after the review: the month arithmetic followed the session's time zone (a non-UTC server or session would
have made months with gaps or overlaps); the functions now run in UTC. Dropping a month locks the parent table, so
audit writes (and the fail-closed reads behind them) can wait up to the 2 s lock_timeout once a month; two runs at
once: the loser errors, housekeeping logs it and retries next run.

## 47. PgBouncer and a read replica (2026-11-11)

The design review's item 6, done for practice (the user's choice: kind through CNPG, compose too). Every service
process holds its own pool (DB_POOL_MAX); at scale that's hundreds of Postgres connections. Now the services connect
through PgBouncer in transaction mode: compose runs one (`pgbouncer/`), kind CNPG's Pooler (two pods), the same image
(1.25.1) in both. Measured: 13 service processes share 3 server connections. Two things transaction mode breaks, both
handled: psycopg prepares a statement after its 5th use (PgBouncer 1.21+ keeps them: `max_prepared_statements`), and
the statement timeout the app sent per connection in `options` (PgBouncer refuses `options` outright; told to track
the parameter instead, it connects and silently drops the timeout: both tried). The timeout now lives on the login
role (`ALTER ROLE giodat SET statement_timeout`, where each environment makes the login) and the services send none
(`DB_STATEMENT_TIMEOUT_MS=0`). `migrate` and `db-login` connect to the primary directly: migrate holds a session
advisory lock, which transaction mode can't keep.

Reads that tolerate a replica's lag (the audit log reader, usage, tenant stats) go to `DATABASE_READ_URL`; on kind
CNPG's `-r` Service (any ready instance: never empty while the cluster serves). Nothing that re-reads a write goes
there: the admin lists stay on the primary (an admin reloads them right after a change). Compose leaves it empty
(the primary). Not done: a pooler for the read side, and a fallback when the read URL fails (with `-r` it fails only
when the whole cluster does).

## 48. Distributed tracing with OpenTelemetry (2026-11-11)

The design review's item 9 (one of its smaller points), done for practice; the user's choice: Jaeger, the Python
services. Trace ids already ran from the request through every outbox message to every worker, in logs only. Now
spans: one per API request (named by route template, like the metrics), per pipeline message, per reconciler or
housekeeping run, with Postgres, HTTP and S3 calls as children (the standard instrumentations). The design keeps the
layers: `obs.span()` is a hook that does nothing until `__main__` installs the OpenTelemetry adapter
(`adapters/tracing.py`), so services still import only `obs`. One id, not two: a root span takes the current trace id
(generated ids are W3C-shaped), so the worker's span joins the trace of the request that wrote its message (as a
second root in that trace: the hop through the outbox carries the trace id, not the parent span), and a log line's
`trace_id` opens its trace. Where a trace starts: a pipeline's trace starts at the finalizer (the storage event that starts it carries no trace
id; the upload request is its own trace: tying them would mean keeping the request's trace id on the version). A
database, HTTP or S3 call with no span of ours around it is not recorded (a sampler rule): on the first run the
relay's polling made 872 one-span traces in ten minutes. Not traced: the relay's ticks (every 0.5 s; empty spans), the extractor (no network), the
web apps (the other option; their server actions start the API's spans today). Jaeger keeps traces in memory, capped at 20,000 (`observability/jaeger.yaml`): a lab,
not retention. On Kubernetes only the ingest port is open in the cluster (a NetworkPolicy); the UI has no login, so it
is reached only through `kubectl port-forward`. FastAPI 0.16x traces requests itself once a global tracer exists: its
span would be the root, before our middleware sets the trace id, so it's switched off (`telemetry={"tracing": False}`;
found on the stack, not by the first tests, which never set the global tracer). A client's `X-Request-Id` picks its
request's trace id: it can pile its own requests into one trace, no one else's data (attributes hold no content).

## 49. The deleter acts on what Postgres says, not on what a message says (2026-11-12)

Found by the security audit of 2026-11-11 (finding 1). Every stage worker may write the retry topics (it parks its own
retries there), and the retrier republishes a retry into the topic its envelope names. So a compromised worker
(the extract worker handles text from hostile files) could send anything into `files.deleted`, and the deleter
deleted the bytes and index chunks of whatever file and storage key the message named, and purged whatever user it
named: other tenants' data destroyed while Postgres still said `indexed`. Every other stage was already safe: it
loads its record and acts on its state (invariant 2). Now the deleter does too: a version's bytes go only when its
record is dead (for a whole-file deletion, the file deleted), with the keys and upload id from that record; a purge
only when the user carries `purge_requested_at` (migration 015, set with the job in one transaction) and the message
names the user's own tenant. A refusal is counted (`giodat_deleter_refused_total`) and logged. Not done: per-stage
retry topics with their own ACLs (a worker could still re-inject a genuine-but-old message into another stage, which
the stages' own checks make harmless).

## 50. Which links on the kind lab are encrypted, and which are not (2026-11-12)

Stated after the security audit of 2026-11-11 (finding 7; class 15 asks for it). Encrypted and verified: the app to
Elasticsearch and to Kafka (the operators' CAs), Terraform to OpenBao and to its state bucket, ESO to OpenBao. Not:
the services to PgBouncer and Postgres (libpq's default `prefer`: encrypted when offered, the certificate never
checked), to Valkey (its password in clear), to SeaweedFS's S3 (signed requests, the bytes in clear), to Jaeger and
the embeddings service. The lab trusts its pod network: anyone who can watch it already controls a node. A real
deployment either runs a service mesh with mTLS between every pod, or turns each link on (`sslmode=verify-full`
with CNPG's CA, Valkey's TLS port, HTTPS on the S3 gateway). Compose's links are all plain: dev only. Also from the
audit: the OIDC refresh store's AES-GCM now requires the full 16-byte tag (`authTagLength`); it wasn't exploitable
(the blob's layout fixes the tag's position), but Node accepts a 4-byte tag without it.

## 51. Postgres backups outside the cluster (2026-11-12)

The user's request, to imitate a real deployment: the kind lab's base backups and WAL went to the cluster's own
SeaweedFS, so losing the cluster lost its backups too. They now go to `deploy/pgbackups`, a store in the same shape
as Terraform's state bucket (43): its own SeaweedFS container outside the cluster, its own volume, HTTPS with its own CA
(with proper CA extensions: Python 3.13+, barman's, refuses a CA without keyUsage), an admin key only its setup
uses and a CNPG key for the one bucket. CNPG's key is born in OpenBao (`giodat/pgbackups`), so ESO hands it to the
cluster like every other credential; the CA reaches the chart's `endpointCA` as a Secret (a public certificate). The
store joins kind's Docker network (the cluster reaches it by name, as it reaches OpenBao) and publishes only on
127.0.0.1. Not done, said plainly: versioning or object lock (SeaweedFS's Write right covers removing versions, and
barman's retention deletes weekly); a real deployment keeps backups in another account or region with object lock,
where the cluster's key can write but not delete. Found by the review: `weed server` also listened on kind's
network with its filer, master and volume ports, and the filer has no auth: any pod could have read or deleted the
backups. Those now bind to the container's loopback (`-ip=127.0.0.1`, the S3 gateway alone outside); the tfstate
store the same. The old in-cluster backups (81 objects, the bucket) were deleted with the user's OK: barman's
retention no longer reached them, so deleted data would have stayed (security class 9).

## 52. Migrations serialised across the cluster (2026-11-12)

The user's decision on 29's open question. Advisory locks are scoped to a database (the lock includes the database),
so two databases of one Postgres server never saw each other's migrate lock, and 008/011/012, which create and drop
roles (per server), could race. `migrate` now first takes a second advisory lock in the server's maintenance database
`postgres` (every runner can reach it, whatever its own database), under a key of its own (`CLUSTER_LOCK_KEY`: a
database itself named `postgres` takes both locks, which with one key would wait on itself), then the old
per-database lock as before (an older runner still excludes a newer one). Where the migrate login may not connect to
`postgres` (some managed services), the run logs a warning and goes on with the per-database lock: the old behaviour,
never a failed deploy. Tested deterministically: a holder takes the cluster lock, the migration is seen waiting in
`pg_locks`, nothing is applied until the holder lets go.

## 53. Usage metering for billing: the plan (2026-11-12)

Settled with the user in a grilling session; not built yet (STATUS). Terms: GLOSSARY "Billing".
- **Giodat meters, a billing provider prices and invoices.** Giodat is the source of truth for what was used, never
  for what it costs: allowances and overage prices live in the provider's price plans. Billing never blocks usage
  (the quota and rate limits keep protecting the system; a metering bug can't lock a customer out).
- **Meters:** seats (a user who acted in the period: any audit event with them as the actor; once per period),
  storage (the daily end-of-day snapshots averaged over every day of the month, decimal GB-months, 3 decimals; days
  before a tenant existed count as zero), AI input tokens and AI output tokens per model (recorded separately on every
  ask from release; a degraded answer meters nothing). Searches, uploads and downloads stay usage, not billed.
- **Billing period:** the calendar month, UTC. **Close:** 3 days after it ends, each tenant's meters are frozen; the
  frozen record is what's billed, forever, and never recomputed (the audit log is pruned after ~13 months, and a
  recount after that would be wrong). Corrections are **adjustments**: separate, dated, with a reason, recorded by
  operators only (the operator console, audited); for now operators apply them in the provider by hand (providers
  differ on corrections). First billed period: the first full month after release.
- **Push:** after the close, through a provider-neutral port, never in a request, idempotent per tenant, period and
  meter. Built with the closed rows as the queue, not the outbox (the user's choice at build time: no new topic,
  worker or credentials): housekeeping pushes each closed, unpushed period of a linked tenant and marks it; the close never waits for the provider; an unsent push alerts after a day. A tenant is
  pushed only once an operator set its billing customer id. First version: a fake adapter writing a file; a real
  provider is one adapter later. Operators can download a period.
- **Who sees what:** tenant admins their own tenant's running totals ("so far"), closed periods, adjustments and seat
  lists, as quantities, never prices; operators every tenant plus close and push status.
- **Records:** closed periods and adjustments kept 10 years (a setting), even after the tenant is deleted. Each
  closed period keeps its seat list (user ids) to answer disputes. A user's purge replaces their id in every list
  with "an erased user (purged on <date>)": the list keeps its length, the count matches it, nothing identifies the
  person. A tenant still disputing gets a manual adjustment; disputes over erased users should be rare.
- **Structure:** metering extends the usage area (modules beside `usage.py`, per the 2026-11-03 folder ruling); the
  billing provider is a new external system: a port, its adapters, the fake.
- **Settled while building (the reviews, the user's rulings of 2026-11-12):** a purged user gets an erased seat
  (migration 019) that stands for them from then on: the rollup counts them by it, so a day they acted on keeps their
  seat and their id never comes back from the audit log. A purge is for good as far as billing goes: reactivated,
  they still count as the erased user, and a second purge keeps the first date. A purge without an erased seat (still
  running, or finished before 019, whose seats are 018's placeholders) is never counted by id; the cost is one
  uncounted day for a purge running at the upgrade. A missed close is caught up on the next run, but never for a
  month past the retention (its record and rollups may be gone; closing it again would push it twice). The CSV
  download is audited (`billing.export`) and refused without its audit entry, like the other data-returning reads.

## 54. Monitoring on kind: kube-prometheus-stack, compose's rules (2026-11-12)

Kind had no Prometheus: none of the alert rules (outages, stuck stages, the security signals, `BillingPushBehind`)
could fire there. The user chose the full kube-prometheus-stack (the usual production shape: the operator,
Prometheus, Alertmanager, Grafana, kube-state-metrics, node-exporter; metrics-server beside it) over a plain
Prometheus. Decisions:
- **One set of rules:** kind loads `observability/alerts.yml` as it is (compose's file); kind's scrapes carry
  compose's job names, so the rules' selectors match on both (a deploy test pins both). Where Kubernetes differs, the
  rule says so in the same file: `WorkerDown` adds kube-state-metrics' available replicas (no pod, no target), a half
  that matches nothing on compose.
- **Consumer lag:** Strimzi's own Kafka Exporter (its credentials) instead of a second exporter with a KafkaUser.
- **Exposure:** no route; port-forwards only. The metrics port answers Prometheus's pods only, and inside `monitoring`
  only Prometheus, Alertmanager and Grafana open connections (Alertmanager's API has no login: a pod that reached it
  could silence the security alerts). Grafana's chart wanted a ClusterRole reading Secrets everywhere: a Role in
  `monitoring` instead (class 13, found by the review).
- **Where alerts go:** email, as a team would get it; in the lab a mail catcher (Mailpit) stands in for the mailbox. A
  real deployment: an SMTP relay over TLS, and a pager for `severity: page`.
- **Not yet:** kind's control-plane components aren't scraped (bound to localhost).

## 55. Ask on kind: an outside model service, like Claude's API (2026-11-12)

Kind could only answer extractively (no way to give it a key). The user wanted the local model as an *external*
service, the way production calls Claude's API, and one setup for both:
- **One switch:** `var.llm_backend` (extractive | anthropic | ollama); the key lives in OpenBao (`llm`) and reaches the
  two APIs only. Claude's key is the user's own: never generated, never in the repo.
- **The local model outside the cluster** (`deploy/llm`, like the backups store): Ollama on a Docker network with no
  way out; nginx in front with its own CA, a bearer key and one call (POST /api/chat: no pull, no delete). The app
  gained `OLLAMA_API_KEY` (a secret) and `OLLAMA_CA_CERT`: TLS is verified against it, never skipped.
- **The model isn't copied:** compose's volume is mounted read-only; Ollama rewrites its manifests as it starts
  (manifests-v2), so those (bytes) are copied into a tmpfs and the blobs (gigabytes) linked.
- **Differences from Claude's API, kept:** a bearer header (Anthropic's is `x-api-key`), and a lab CA (a public one
  there). nginx compares the key as a plain string (no constant-time check): the lab only.

## 56. Kind is the dev stack, compose the second (2026-11-12)

The user's decision: verify on kind first, because it is the closer one to production. Compose can't show a whole
class of bugs, and kind caught them on a single day:
- an overlay's resources without a namespace;
- an ESO store's namespace condition, and OpenBao's token review;
- a chart's RBAC reading every Secret;
- ports a PodMonitor couldn't see;
- a JSON patch dropping two CA volumes;
- an outside service's DNS name;
- a Postgres replica crash-looping for a day.
- **Two commands:** `make kind-up` (build, load, clean the nodes and the build cache, apply, roll; 3-4 minutes, like
  compose's `make up`) and `make kind-e2e` (the three suites through port-forwards, which stop however it ends).
- **Compose stays** for what only it has (`make load-ingest`'s scaled-down settings, the OIDC mock until kind has SSO,
  CI's `e2e.yml`) and before a release. Never both at once: rootless Docker's per-user kernel key quota (200) can't
  hold both stacks' containers. Compose's Postgres alone serves the Postgres test variants.
- CLAUDE.md's Commands, commit rule and Tests say so (the user agreed to the edit).

## 57. SSO on kind: the identity provider outside the cluster (2026-11-12)

Kind signed people in with the dev login only, so production's sign-in and token refresh were never exercised there.
- **The IdP outside the cluster**, as a real one is (`deploy/oidc`): compose's mock (oidc/config.json: `default`
  for the customers' IdP, `staff` for the company's), on kind's network as `oidc.localhost` and on 127.0.0.1:8090. The
  browser and the pods use the same URL: the issuer in a token is the URL it was asked through. Plain HTTP as
  compose's mock (a real IdP: HTTPS, public certificate).
- **One switch, `var.sso`** (`auth.tf`): an `auth-<app>` ConfigMap per app, its dev-login values or its IdP's; the
  overlay removes the base's own values for those settings (an `env` entry would win). Invariant 11 holds in one map,
  `issuer_of`: api, web and admin-web trust `default`, api-internal and operator-web only `staff` (user ids prefixed
  `staff-`); a deploy test pins it. The web apps' client secrets come from OpenBao (`oidc`).
- **Off by default:** the stack tests sign in with the dev login. `make kind-oidc-refresh-check` (sso on): two web
  pods behind a throwaway round-robin balancer keep a user signed in across rotations, one refresh at the IdP each.

## 58. GitOps on kind: Argo CD deploys the `lab` branch (2026-11-18)

Kind was deployed by Terraform applying the overlay from the working tree, with `:dev` images rolled by a restart:
what ran was never a commit, and nothing reverted a manual change. The user's choices:
- **Argo CD reads Gitea's `lab` branch** (`argocd.tf`), the lab's Git server, as production deploys from its Git.
  `main` stays the user's: `make kind-up` may push `lab` only (a standing OK), never `main`.
- **A write-back commit by digest:** `kind-up` pushes the images, then commits this tree (committed or not, built in a
  temporary index: the working tree, the index and the branch stay as they are) on top of HEAD, with the overlay's
  images pinned to the pushed digests, and force-pushes it as `lab` (with lease). What runs is always a commit, the
  images exactly the ones built; a new digest rolls the pods, so no restart step. It's the shape of Argo CD Image
  Updater's write-back, without another controller. Verifying on kind before committing (CLAUDE.md) still works:
  uncommitted work rides in the `lab` commit.
- **Argo CD owns the app's manifests, auto-sync with prune and self-heal:** a kubectl change to them is reverted (the
  load-ingest check pauses auto-sync for its run). Terraform keeps the operators, the Secrets and the ConfigMaps it
  computes, the outside services and Argo CD; it forgot the app's resources (`removed`, not destroyed) for Argo to
  adopt. Argo's project allows the two namespaces the overlay renders (`giodat`, `monitoring`) and its eleven kinds,
  nothing cluster-wide: a commit to `lab` can't grant itself cluster roles.
- **The setup Jobs are hooks:** with a ttl, a plain Job would be recreated by auto-sync for ever. `db-login` and
  `migrate` run PreSync (migrations before the new pods, invariant 16: a failed migration stops the rollout);
  `init-buckets` and `init-es` during the sync, once what they need is up.
- **Found on the way: kube-proxy in nftables mode.** With Argo's Services the NAT rules passed ~300 and every
  kube-proxy sync failed ("Message too long"): iptables-nft enlarges its netlink buffer only with SO_SNDBUFFORCE,
  which rootless Docker refuses, and stays at the 208 KiB default (`net.core.wmem_default` can be set only on the
  host). New Services silently got no routes. `nft` falls back to SO_SNDBUF (up to `wmem_max`) and updates
  incrementally: kind.yaml sets `kubeProxyMode: nftables`, `kind-up` switches an older cluster. Traefik publishes
  127.0.0.1 in the Ingress's status (Argo counts an Ingress without an address as never ready).
- **Known limits, kept:** the overlay needs kustomize's `LoadRestrictionsNone` (it reads repo files outside its
  folder), which also lets a `lab` commit read files on Argo's repo server (its TLS key) into a ConfigMap: fine while
  only the user pushes `lab`; the fix is the overlay's files under `deploy/k8s/` and no flag. And `kind-up` pushes
  untracked files not in `.gitignore` too (it lists them): a stray file with a secret would reach Gitea.

## 59. An upgrade drill on kind: back to the previous release, then forward, under traffic (2026-11-18)

Invariant 16 says migrations only expand, so the previous release keeps working on this one's schema while a rollout
runs; nothing proved it. `make kind-upgrade-drill`:
- **Under traffic** (`kind-traffic.py`, shared with the rollout check): the routed apps, plus a signed-in user of the
  drill's own tenant reading through the API (files, me, search: Postgres and Elasticsearch). Only 200 counts. Not
  `/readyz`: its 503 is a pod asking to leave the rotation, which the first run showed it does when the machine is busy
  (a 1 s readiness timeout during builds and `migrate`): the mechanism working, not a failed request.
- **Back, then forward:** the previous release's images (`PREVIOUS`, default Gitea's `main`: what was last released)
  are built from its own checkout, tagged `previous` in the lab registry (the cleanup keeps tagged images) and
  deployed the GitOps way (`kind-deploy.sh`, the same path as `kind-up`); the old code then runs against this
  release's schema, the exact state of a rollout after `migrate`. Then `make kind-up` rolls this tree in.
- **Today's manifests with the previous images:** the previous release may predate kind's overlay. That limits which
  releases qualify: the first run used Gitea's `main` of 2026-11-07, older than kind's hardening and Elasticsearch's
  TLS, and failed for that (its adapter ran as root; its API didn't know `ES_CA_CERT`: search 500), not for its
  schema. A release before 9fb9aeb (2026-11-12) can't be drilled; pass `PREVIOUS=` a commit that ran on kind.
- **What it found, with 9fb9aeb** (2026-11-12, before metering's schema): the old code on the new schema answered
  every read (invariant 16 held for reads), but the rollouts themselves dropped requests (502s from the edge) when
  every pod rolls at once on the CPU-capped lab, which the one-at-a-time rollout check never showed:
  1. the 5 s pre-stop pause was shorter than the edge took to drop a stopping pod: now 15 s (the usual production
     value; the grace period of 120 s still covers it plus the slowest ask);
  2. the APIs' liveness check gave up after the default 1 s and had no startup allowance: a new pod, slow on a busy
     node, was restarted while serving just as the old ones retired, and no API pod was left. Now 5 s per check, and
     a startup probe (60 s) before liveness begins: liveness restarts a hung process, not a slow one.
  After both: 0 failed requests in 17,637.
- **Not covered yet:** `migrate` applying a migration while the old code serves (the drill starts on the new schema,
  so the forward step has nothing to migrate: a migration that locks a table, or breaks old code only while it runs,
  would pass), and writes (uploads, shares, versions, the outbox messages old workers consume). Both need a database
  at the previous release's schema, and traffic that writes (STATUS g).

## 60. Kafka and Elasticsearch on three nodes each: tried, measured, reverted (2026-11-18)

One ES node and one Kafka broker mean a node lost is an outage, and their PodDisruptionBudgets block every drain.
Three of each were built and run (the user's choices: one per kind node, the control plane taking the third; the
lab's sizes, 768 MB / 512 MB heaps; Kafka's topics at 3 replicas, min.insync.replicas 2). It worked: both clusters
healthy, every partition's three replicas in sync, the ES index with a replica on another node, the rollout check
clean. But this machine has 6 CPUs: during the stack tests kind took up to 4.3 and the local model 1.4-2.2, so asks
and indexing ran past the tests' limits (the ask and both version tests failed, twice; they pass with one node of
each). The user chose to go back to one node each and record k as needing a bigger machine. Learned on the way, kept:
- **Kafka can't be grown or shrunk in place here:** its controller quorum is static and Strimzi 1.3.1 has no way to
  change the voters safely (new empty controllers can outvote the old one and wipe the metadata). Re-forming works
  (RUNBOOK): at an idle moment, the pool and its volumes deleted with the operator paused, a new pool applied; the
  Kafka resource keeps the cluster id and certificates, the operators recreate topics, users and ACLs, and consumers
  start from `earliest`. Done twice (1 to 3, 3 to 1) with nothing lost.
- **ES's disk watermarks are in free space on kind** (10 / 6 / 3 GB): its nodes see the host's whole shared disk, and
  at 91% of 295 GB the default percentages refused a replica with 26 GB free (at 95% they'd make the index read-only).
  `es/chunks-index.json` sets `auto_expand_replicas: 0-1` (a replica wherever there's a second node).
- **Docker 29 dropped `builder prune --keep-storage`:** kind-up's cleanup had done nothing and the build cache grew to
  30 GB (the disk at 94%); now cache unused for two days goes, and the lab's dangling images.
- **Order matters when moving pods off a node:** lowering the control plane's cap before ES and Kafka had left it
  starved the API server; CNPG lost it, failed its primary's liveness and failed over (to giodat-pg-2, cleanly).
  Lower a node's cap only after what it holds has moved.

## 61. The edge limits each address before the API does; no external load balancer on kind (2026-11-18)

The user asked whether an API gateway should do rate limiting and authentication, as production usually puts one in
front. The split chosen: the edge does the coarse, cheap part, the app keeps everything that needs the user.
- **At the edge (Traefik middlewares on the public Ingress, deployed with the app):** a rate limit per source address
  (50/s, burst 400) and a cap on requests in flight (200). Above the API's own per-IP limits (1200/min, burst 200),
  so those still decide in ordinary overload; the edge stops floods before an API pod spends a thread on them. No
  body-size limit there: upload bytes never pass the Ingress (presigned, straight to storage), the API refuses bodies
  over 1 MiB before any token check, and Traefik's buffering middleware would hold every response in memory.
  Created in an earlier sync wave than the Ingress that names them (else Traefik drops the routes until they exist).
- **In the app, unchanged:** authentication (pinned JWT checks), per-user and per-tenant limits, tenant isolation and
  roles: they need the user and the tenant, and must hold when a request reaches the API another way (a misrouted
  service, an internal caller, a gateway misconfigured or bypassed) (invariants 3, 4, 8). Token checks at the edge
  as well would mean another gateway (Traefik's open-source edition has no JWT validation): not worth it now.
- **The source address on kind is this machine** (every client comes through kind's NodePort): per address means per
  everything here. Behind a cloud load balancer the client's own address must be kept (externalTrafficPolicy Local
  or the PROXY protocol) for these limits to be per client.


