# Design review (2026-11-19)

> The second design review, after the first (`DESIGN_REVIEW_2026-11.md`, 2026-11-02) was almost entirely done. From
> reading the code, the design log and the deploy config; nothing was run for it, so the fairness (2) and Postgres (3)
> points are reasoning, not measurements. Progress is tracked in docs/STATUS.md ("Design review, 2026-11-19").

The design is sound, and the structure doesn't need to change. The risks left are about what happens with many
tenants, not about how the code is organised.

## What holds up well

- **Each consistency rule lives in one place:** status changes and their messages in one transaction, every consumer
  safe to run twice, Postgres deciding access with search re-checking every result, bytes and quota released together
  (`ending.py`).
- **Hostile files are contained:** direct to storage, verified in a worker, scanned before anything reads them, parsed
  in a sandbox with no network; credentials per service.
- **Degrading is designed in:** an outage never fails a file; search answers keyword-only without the embedder; ask
  falls back to quoting passages; dependency outages show in `/readyz`.
- **The lab rehearses production:** operators, GitOps, backups proven by a restore, an upgrade drill.

## What I'd improve, in priority order

**1. Tenant isolation is only as strong as each query** (security; before the first outside customer)
- **Why:** all tenants share one Postgres with no row-level security, one Elasticsearch index and the same buckets
  (keys prefixed by tenant). What keeps them apart is that every query remembers `tenant_id`. Today it does (three
  audits checked), but it's a convention: one new repository method that forgets the filter leaks across tenants and
  no test fails. It matters more with the platform direction (more areas, more queries, new contributors).
- **Improve:** a structural check over every repository method: a test that runs each tenant-scoped method from a
  second tenant and expects nothing back; or Postgres row-level security keyed on a per-transaction setting (with
  PgBouncer in transaction mode: `SET LOCAL` in every transaction). Start with the test.
- **Effort:** the test small to medium; row-level security medium.

**2. One tenant's bulk upload delays everyone's** (fairness; before bulk import or connectors)
- **Why:** pipeline messages are keyed by file id and processed in order, 3 partitions per stage, one consumer per
  partition. A tenant importing 50,000 files fills those queues and every other tenant's uploads wait behind them for
  hours; `load-ingest` proves a backlog finishes, not how long others wait. The partition count also caps each stage
  at 3 concurrent files, however many workers run.
- **Improve:** more partitions (safe: keyed by file id, idempotent consumers); then a cap on a tenant's in-flight
  files where stage messages are released (the relay holds the extra back), or a separate bulk lane (topics and
  workers of its own) for imports.
- **Effort:** partitions config; the per-tenant cap medium. Decide before connectors: they are the bulk source.

**3. Postgres's limit on the read path hasn't been measured** (scale; when load is planned)
- **Why:** every search and ask writes an audit row in the request and fails if it can't (invariant 10), and every
  search runs the visibility query: read throughput is capped by write throughput on one primary. Partitioning
  (DESIGN_LOG 46) and PgBouncer (47) help; nobody knows the number.
- **Improve:** run the overload probe's search burst long enough to find the queries per second where Postgres becomes
  the limit, and record it. If it's too low: batch the audit writes through a small queue, still fail-closed (a read
  waits for its batch, not a row of its own).
- **Effort:** measuring small; batching medium, only if the number demands it.

**4. Three deployment stacks to maintain** (cost of change; decide soon)
- **Why:** every infrastructure change lands in compose, the kind overlay and their static tests
  (`test_deploy_config.py` changed in 72 of the last 200 commits), and production's target is undecided, so a third
  copy is coming. Kind is already the main dev stack (DESIGN_LOG 56).
- **Improve:** decide the production target. If Kubernetes, kind's manifests become its base, and compose shrinks to
  what kind can't do (CI's `e2e.yml` on the runner VM) or goes. Tests over rendered manifests (architecture candidate 2
  in STATUS) make whichever stays cheaper to change.
- **Effort:** a decision first.

**5. Single-copy background jobs, and billing depends on them** (correctness; small)
- **Why:** the reconciler, housekeeping, relay and retrier run one replica each with no leader lock. That's safe
  (idempotent; a rolling update briefly running two does no harm), but billing's numbers depend on housekeeping
  running every day: the code audit's first finding (an outage day billed as zero storage) is that gap showing.
- **Improve:** fix that finding so billing tolerates a missed day; check an alert fires when housekeeping hasn't
  completed a run within a few hours, not only when its pod is down.
- **Effort:** small.

**6. Search quality is the product, and the least developed part**
- **Why:** hybrid ranks the right document first less often than vector alone (82% vs 86%), cross-lingual is at 50%
  at best, and the evaluation set is 12 documents (STATUS).
- **Improve:** grow the evaluation set with real documents first; then weight the fusion (the keyword list counts
  less) or add a reranker behind a port (DESIGN_LOG 21 anticipates it).
- **Effort:** medium; needs a real corpus.

**7. Smaller points (worth knowing, not urgent)**
- **Encryption at rest:** SeaweedFS has none, and there are no per-tenant keys. For enterprise customers: S3 with
  server-side encryption under a key manager; per-tenant keys would let a tenant purge destroy the key in one step.
- **Tenant export and offboarding:** no "export everything" for a leaving tenant; contracts usually require one.
- **The memory twins:** keeping them identical to Postgres costs more as the code grows; the code audit found real
  drift (update fields). DESIGN_LOG 26 keeps new areas Postgres-only (right); the core's twins need the guard.

## What not to change

The outbox and idempotent stages rather than a workflow engine for the pipeline; synchronous endpoints with ask
capped; one modular monolith; raw SQL. Each was decided with reasons (DESIGN_LOG 3, 4, 21, 26), and nothing here argues
against them.

## Suggested order

1. **Now (small):** 5, and the code audit's billing bug.
2. **Before outside customers:** 1 (the isolation test); decide 4.
3. **Before connectors or bulk import:** 2.
4. **When load is planned:** 3; 6 alongside, once real documents exist.
