# Design review (2026-11-02)

> The full design-review answer as given, unedited. Status since then: item 2 is **done**
> (`ASK_MAX_CONCURRENT`, see README "Ask your documents"); items 3, 5 and 8 are **done** (`reindex`, DESIGN_LOG 18; the `embeddings` service, 19; `docs/RUNBOOK.md`); item 1 is **done** except gVisor (OCR in the sandbox, per-service credentials, the no-network `extractor`; DESIGN_LOG 15–17). Progress is tracked in CLAUDE.md "Open items".

The design is good. It's better than most systems at this stage: it's built for failures, retries and messages arriving twice, not just the happy path. Where it falls short is less about structure and more about what happens at scale and how far one compromised part can reach.

Below is what I'd keep and what I'd improve, in priority order. This is based on the code and design log I read during this session's reviews and three audits, not on running it under load.

## What's good (keep it)

- **Upload path:**
  - Bytes go straight from the browser to storage, never through the API.
  - "Complete" is a check, not trust: the API only checks the file exists, and a worker verifies size and SHA-256.
  - Uploaded files are scanned for viruses before anything else reads them, and only the scanned copy is passed on.
- **Consistency model:**
  - State changes and their Kafka messages are written in one database transaction (the outbox pattern), so neither can happen without the other.
  - Every stage is safe to run twice.
  - Retries go to delayed retry topics instead of blocking a worker, and the reconciler catches anything that still gets stuck.
- **Access control:**
  - Postgres is the source of truth for who can see what.
  - Elasticsearch filters by access first, and Postgres re-checks every search result, so a slow index can't leak a deleted file or a revoked share.
  - Security filters are built on the server from the token.
- **Tenancy and admin:**
  - Rate limits apply per user, per tenant and per IP, and the per-IP limit runs before the token is checked.
  - The tenant console and the operator console are separate, and the internal API trusts only the staff identity provider.
- **Engineering:**
  - Services depend on interfaces, with in-memory versions that behave like Postgres, so one test suite checks both backends.
  - Migrations are versioned, and the important rules are written down as invariants.

## What I'd improve

**1. The extract worker can reach far too much (security, highest priority)**

The worker that opens hostile files can reach the database, all storage buckets and the LLM key.
- **Why:**
  - Text extraction runs in a sandboxed child process with memory and CPU limits, but OCR (poppler and tesseract) runs in the worker itself. These libraries have a long history of security bugs.
  - All containers share one environment: the same Postgres superuser, S3 keys, JWT secret and `ANTHROPIC_API_KEY`.
  - So one malicious PDF that exploits poppler gets the worker's credentials, and with them every tenant's data.
- **Improve:**
  - Move OCR inside the sandbox.
  - Run extraction with no network access (gVisor, or a container with no network).
  - Give each service its own credentials:
    - the extract worker: read the clean bucket and write artifacts only;
    - workers: a Postgres role that can't run DDL;
    - only the API: the LLM key;
    - only the API: the JWT verification secret.
- **Effort:** medium, mostly deployment config.

**2. Slow LLM calls can starve the whole API**
- **Why:** questions (`/v1/ask`) call the LLM synchronously on the API's 64 worker threads, with a 30-second timeout. One tenant's allowed rate (300 per minute, so 5 per second) times 30 seconds is about 150 calls at once if the LLM is slow. That's more than the 64 threads. Uploads, search and downloads on that instance then queue behind them.
- **Improve:**
  - The simplest fix is a separate limit on concurrent LLM calls per process (for example at most 16, otherwise return 503 right away).
  - Better: run questions on their own API deployment, or make the endpoint async with streaming.
- **Effort:** small for the concurrency cap.

**3. No way to rebuild the search index**
- **Why:**
  - Elasticsearch only holds data derived from the extracted text (`artifacts/.../chunks.json`) and Postgres, but there's no command to rebuild it from them.
  - You need one for:
    - changing the embedding model (old and new vectors can't be mixed);
    - switching on tenant routing on a new index;
    - recovering from losing the Elasticsearch cluster;
    - fixing a mapping mistake.
  - Today the only path is Elasticsearch's own `_reindex`, which needs the old index to still exist.
- **Improve:** a `python -m searchsvc reindex --into chunks-vN` command that streams indexed versions from Postgres, re-embeds them from their artifacts, writes to a new index, then moves the alias.
- **Effort:** medium. This also makes the routing switch procedure in the README simpler.

**4. The audit log will become the biggest, hottest table**
- **Why:**
  - Every search, question, download and upload writes a row, and the writes are fail-closed: if the write fails, the user's read fails too.
  - Usage counters are computed from those rows. Rows are kept 13 months and removed with `DELETE`.
  - At real search traffic this means hundreds of millions of rows, slow rollups, and the table and its indexes bloating after the big deletes.
- **Improve:** split the audit table into monthly partitions (a Postgres feature) and drop whole old months instead of deleting rows. Optionally keep raw search and question events separate from security events.
- **Effort:** medium (one migration plus changing the purge).

**5. Embeddings: the default embedder isn't semantic, and it runs in the API process**
- **Why:**
  - `EMBEDDER=hashing` (the default) is a placeholder, so "vector search" adds nothing semantic until `sentence-transformers` is configured.
  - That model then runs on the CPU inside every API and index-worker process. Model memory is multiplied by every instance, and every search embeds its query on the API's threads.
- **Improve:** run a small separate embedding service, or use an embedding API, behind the existing `Embedder` interface. Record the model name with the index so a model change forces a reindex (see 3).
- **Effort:** medium.

**6. Connection count and Postgres load as you scale out**
- **Why:** Every API instance and worker has its own pool of up to 10 Postgres connections, and the reconciler, relay and housekeeping run as separate processes. 20 API instances plus 15 workers can open over 300 connections. Every request also does at least the access, audit and identity checks on Postgres.
- **Improve:**
  - Put a connection pooler (PgBouncer, transaction mode) in front of Postgres.
  - Later, send read-only queries (lists, usage, the audit-log reader) to a read replica.
  - Keep the identity cache as it is.
- **Effort:** mostly ops.

**7. Per-process state that matters once there are many instances**
- **Why:** these are each documented, but they add up:
  - Suspending a tenant or deactivating a user takes up to 30 seconds to reach every API process (per-process identity cache).
  - The web apps need sticky sessions so OIDC token refreshes don't collide.
  - The admin "purge user" action runs inline in one request.
- **Improve:**
  - Invalidate cached identities through Redis publish/subscribe (a few lines), so suspension is immediate.
  - Move the OIDC refresh cache to Redis, so the web apps no longer need sticky sessions.
  - Run user purge as a background job through the outbox, so a user with thousands of files can't time out the request.
- **Effort:** small to medium each.

**8. Backups and disaster recovery aren't designed yet**
- **Why:**
  - The README covers running the system, not recovering it. Postgres point-in-time recovery, storage versioning or replication, and the order to restore in (Postgres, then storage, then rebuild the index, see 3) aren't written down.
  - The outbox and reconciler would make a restore mostly self-healing, which is a strength worth documenting.
- **Improve:** a short recovery runbook, plus storage bucket versioning or object lock on the clean bucket.
- **Effort:** small, mostly documentation.

**9. Smaller design points (worth noting, not urgent)**
- **Tracing:** trace ids exist in logs and messages, but there's no distributed tracing (OpenTelemetry). It would help with "why was this upload slow".
- **Sharing needs a prior sign-in:** you can only share with people who have signed in once. Syncing users from the identity provider (SCIM) or invitations would fix it; it's already in the product list.
- **ACL changes rewrite every chunk:** for a large, widely shared file, each share change rewrites all its chunks in Elasticsearch. That's fine at today's scale. If share changes become frequent, store ACLs per file and join at query time, or batch the updates.
- **Search depth:** every search fetches 250 chunks to keep pages consistent. Measure the latency on the real cluster.

## Suggested order

1. **Security first:** 1 (OCR in the sandbox, per-service credentials) and 2 (the LLM concurrency cap). These are about risk, not scale, and 2 is a small change.
2. **Before real traffic:** 3 (reindex command) and 5 (a real embedding model). Most of the other items depend on these two.
3. **When the load shows it:** 4, 6 and 7.
4. **Alongside, as documentation:** 8.

The overall structure (outbox, idempotent stages, Postgres as the authority, direct uploads, separate consoles) doesn't need to change. The improvements are about limiting damage, isolating slow parts, and operating at scale.
