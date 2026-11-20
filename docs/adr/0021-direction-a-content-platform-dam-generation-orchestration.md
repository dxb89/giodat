# 21. Direction: a content platform (DAM, generation, orchestration)

- Date: 2026-11-03
- Status: Direction, not built; its open questions settled by 26 and 27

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
