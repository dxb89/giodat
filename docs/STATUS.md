# Project status

What is true now and what is open: how the stacks stand, what has been measured, what isn't verified, and the work
left. An item leaves this file once it is done and its commit or ADR records it (history is in git and `docs/adr/`;
recovery paths in `docs/RUNBOOK.md`). Numbers are as of their date. Update it when something gets verified, found
unverified, or a task opens or closes.

## Current state (2026-11-23)

**Kind is the dev stack** (ADR 56): `AUTO_APPROVE=1 make kind-up` deploys this tree (Argo CD syncs Gitea's `lab`
branch), `make kind-e2e` runs the stack tests; compose is the second stack (its own features, CI, before a release).
**One stack at a time** (the machine can't hold both): `docker stop lab-control-plane lab-worker lab-worker2` before
`make up`, `docker compose stop` before kind. A new machine: `deploy/terraform/SETUP.md`; after a reboot: its "Daily
use" (OpenBao must be unsealed before any kind work). Postgres's primary is `giodat-pg-2` since a failover on
2026-11-18.

**Pushing:** `main` only by the user; `make kind-up` pushes `lab` (the user's standing OK). The Gitea runner on this
machine is stopped (the user's choice; `docker update --restart=always gitea-runner-1 && docker start gitea-runner-1`
undoes it); CI waits for the isolated runner VM (`deploy/ci-runner`), so pushed runs queue.

**Last verified** (2026-11-23, on kind): unit + integration on memory and Postgres, `make kind-e2e` 31, 13, 6, `make
kind-load-probe` HELD, `make kind-rollout-check` 0 failed, `make kind-restore-drill` every row. Compose last
2026-11-19 (`e2e.yml`'s steps by hand: API 31, web 13, admin 6). The stack tests need the machine's memory: with
about 5 GB free the local model reads its weights from disk and an ask takes 70-90 s, past web-e2e's 45 s (Tasks:
"kind-e2e and the model").

## Kind closer to production (2026-11-12 to 2026-11-18)

The kind lab resembles production (the user's request); each letter is cited from the code it built. Done: **a**
Pod Security `restricted` enforced; **b** one service account per app, no API token; **c1/c2** default-deny ingress
and egress, each allow naming its callers or targets; **d** HTTPS at the edge (cert-manager, a lab CA, Traefik on the
one mapped port); **e** two copies of the APIs and web apps (rollouts never below two, a PodDisruptionBudget each, a
15 s preStop): `make kind-rollout-check`; **f** the lab's registry and pull-through caches, images always pulled;
**g** the upgrade drill (`make kind-upgrade-drill`, ADR 59); **h** the restore drill (`make kind-restore-drill`);
**i** logs in Loki via Alloy; **j** GitOps with Argo CD (ADR 58); **k** three-node Kafka and Elasticsearch: tried and
reverted (ADR 60). Also: SSO (ADR 57, `make kind-oidc-refresh-check`) and `make kind-load-ingest`.

Open from it:
- **b:** whether Strimzi's broker needs its service-account token (operator-made pods still mount one).
- **d2:** the web apps served under their https origins (AUTH_URL, NEXT_PUBLIC_* and the CSP origins are baked for
  localhost port-forwards, invariant 14; storage and downloads behind their own Ingress hosts): that would catch
  secure-cookie and mixed-content bugs; and an HTTP-to-HTTPS redirect (a second port mapping: a new cluster).
- **e:** no node-failure drill: Elasticsearch and Kafka are single-node with budgets of 0 disruptions, so draining a
  node blocks on them (k would fix it).
- **g:** `migrate` applying a migration while the old code serves isn't exercised, and the traffic only reads (a
  database at the previous schema and writing traffic would cover both); the drill's `upgrade-drill` tenant stays in
  the database. A release before 9fb9aeb (2026-11-12) can't run on kind.
- **k:** needs a bigger machine (or the model elsewhere): with the local model, this machine's 6 CPUs failed the
  ask and version tests on time.

## Measured

- **Coverage** (2026-11-06, CI floors 85%): the Python service 88.97% (lines + branches), `packages/shared` 91.18%
  lines / 90.06% branches.
- **Embedding budget** (2026-11-03, compose): a 3.7 MB text file (1,500 chunks) indexed in 356 s, 768 chunks embedded
  within `EMBED_BUDGET_S`=180, the rest keyword-only (~4.3 chunks/s for token-dense text, ~7 for prose).
- **The local model** (`ministral-3:3b` through Ollama, ADR 30, 55): 8-40 s per answer on an idle machine, grounded
  and cited; only the two APIs reach it.
- **Postgres on kind** (CNPG, ADR 34): failover graceful 183 s, a crash 20 s, data intact. Credential rotations
  (2026-11-11), old values refused: an Elasticsearch user 12 s, the Postgres owner 32 s, the Redis password 102 s,
  a storage key 74 s.
- **Usage rollup and billed-storage settling at scale** (2026-11-23, synthetic data on Postgres 16): at 5,000
  tenants and 3M versions, rollup 3.1 s, settling one day 4.2 s, a month 7.1 s (both run with a 120 s timeout).
  Both read every version per run: past ~30M versions, keep a per-tenant daily total as versions arrive and end (the
  `shortcut:` on `_SETTLE_SQL`).

### Load tests

- **Under load** (`make load-ingest`, 2026-11-06 compose; `make kind-load-ingest` 2026-11-12): 600 uploads from 40
  users of one tenant; the backlog drained in 808 s (kind: 884 s), past STUCK_AFTER_S x MAX_STAGE_ATTEMPTS, every file
  indexed, no duplicates, `used_bytes` equal to the bytes uploaded, the reconciler classing waiting files as backlog
  ~1,200 times and failing none. About 0.7 files/s here.
- **Under overload** (`make load-probe`, the concurrency probe; `make kind-load-probe` through the edge): searches
  and asks far past the per-user limits answer 200, 429 (with Retry-After) or 503, fast, never a timeout or a 500,
  and recover; through the edge (both API replicas) HELD 2026-11-23 (309 fast 429s), and Traefik's own per-address
  limit (ADR 61) refuses a `/healthz` flood itself (692 of 1,200). On kind a search under load takes 8-10 s.
- Capacity numbers and a soak run wait for a production-like environment.

## Unverified

- The Anthropic API call in `adapters/llm.py` (only a mocked HTTP session, unless `ANTHROPIC_API_KEY` was set).
- `deploy/edge-nginx.conf` (not used by compose; never run through `nginx -t`; its web-app block that replaces
  `X-Forwarded-For` is untested). Compose exposes the web apps directly, so there a browser can still choose the
  forwarded address (local dev only).
- In a browser: folder drag-drop (`webkitGetAsEntry` can't be faked by Playwright; tests use the file input).
- OIDC refresh against a real IdP: checked against the mock provider only (compose and kind: two web instances
  behind a balancer, one refresh request per rotation, signed in throughout; `make oidc-refresh-check`, `make
  kind-oidc-refresh-check`). Real IdPs differ. Sticky sessions (`deploy/edge-nginx.conf`) are only the fallback while
  Redis is down.
- Consumer-lag alerts: fire/no-fire cases unit-tested (`make alerts-test`), never fired on real lag; the thresholds
  (over 100 messages for 15 min) are untuned until there's production traffic.
- Downloads in WebKit/Safari: skipped in the browser tests (Linux WebKit shows text/plain attachments inline); Safari
  on macOS is expected to honor `Content-Disposition: attachment`, untested.
- Search pages (`cursor`/`next_cursor`, "More results") and `ES_ROUTE_BY_TENANT`: unit-tested (memory index, fake ES
  session) only. `reindex --route-by-tenant` not run.
- Search quality on real documents and multilingual queries (Tasks: "Search quality").
- The embedder's model download breaks on this network: a fresh `embeddings-models` volume needs the model fetched by
  hand (RUNBOOK "Embedding service down"). Workflows not linted with `actionlint`.
- OCR in the sandbox: the real-tesseract unit test skips where tesseract isn't installed (the dev host); `make e2e`'s
  facet test goes through it.
- The kind lab's recovery paths not yet run: OpenBao after a host reboot (sealed until `setup.sh`; ESO keeps the
  Secrets it has meanwhile), rolling Terraform's state back to an older version (RUNBOOK), a PgBouncer pod or the
  replica failing under load (the reads through `-r`, `postgres_read` in `/readyz`).
- Sharing one extractor between scaled extract workers (`--concurrency N`, "busy" → retried): unit-tested only.

## Open items / next steps

### Decisions pending

- **Remove the in-memory repository? (raised 2026-11-22; the user: leave it for now, to consider.)** `MemoryRepo`
  (~690 lines of `adapters/memory.py`) mirrors `PostgresRepo` (invariant 9): 15 of the month's 20 commits touching
  `postgres.py` changed it too, and it drifts (on 2026-11-23 alone: update fields, `updated_at`, enums, email case,
  the empty email; all fixed, each pinned by a test on both repos). Common practice: test repositories and services
  against the real database in a container; fakes only for external systems with simple behaviour. Options: (1)
  remove `MemoryRepo`, Postgres-only for repos and services, keeping the other memory adapters (store, bus, index,
  scanner, limiters, billing provider) and `drain()` (recommended); (2) Postgres-only for new areas only (ADR 21's
  suggestion); (3) keep both. Costs of (1): the quick run goes from 43 s (memory only) to ~2-2.5 min (today memory +
  Postgres: 3 min 4 s), mostly won back by a migrated template database cloned per test and `pytest-xdist` (a new dev
  dependency); every run needs Postgres (CI already requires it). Steps if chosen: an ADR, the `c` fixture
  Postgres-only, the `memory_only` tests ported or deleted, `MemoryRepo` deleted, invariant 9 and CLAUDE.md's twin
  rules rewritten (a CLAUDE.md diff for the user).
- **`kustomize build` as the deploy tests' source** (architecture review 2026-11-19, item 2; its first step, one
  loader in `test_deploy_config.py`, done 2026-11-23): the tests would check what kind really runs, not the overlay's
  patches. Not in CI: a supply-chain addition, the user's OK first.
- Before going public the user checks the name's trademarks and registers a domain; whether "asset" replaces "file" is
  decided with the first DAM spec (ADR 26).

Fact for planning: `tenants.keep_versions` defaults to 20 old versions per file; 0 keeps none (only the current
version); there is no "unlimited" value.

### Tasks

- **kind-e2e and the model** (found 2026-11-23): right after a deploy, or with the machine short of memory, the local
  model answers in 70-90 s (its weights read from disk), past web-e2e's 45 s; the lab starves, probes time out and a
  port-forward drops (ERR_CONNECTION_REFUSED, "Upload failed"). Seen several times on 2026-11-23 with ~5 GB free;
  passes once the model is warm and memory is free. Fix if it keeps happening: warm the model in `kind-e2e.sh` before
  the browser suites, or give web-e2e's ask a budget from the API's `LLM_TIMEOUT_S`.
- **Housekeeping, reviewed 2026-11-21** (read, nothing run): its jobs run one after another (`Housekeeper.run_once`),
  on purpose: the usage rollup must finish before the billing close. Left:
  1. `expire_idempotency_keys` is one unbatched UPDATE (`postgres.py`): after a backlog (housekeeping down for days)
     it can pass the 5 s `statement_timeout`, roll back, and fail the same way every hour, for good. Fix: batch it like
     `_purge`; test: a backlog larger than a batch ends cleared.
  2. Pruning takes at most 500 versions a run (`versions_to_prune`), ~12k a day: a big tenant lowering `keep_versions`
     waits days for its quota back. Raise or loop only if that happens.
- **The migration runner can't build an index CONCURRENTLY** (found 2026-11-23): a `-- migrate: no-transaction`
  `CREATE INDEX CONCURRENTLY` deadlocks with a second runner waiting for the advisory lock (the build waits for the
  waiter's statement, which waits for the build's lock); README and `migrate.py` warn about it. Fix when a large table
  needs one: wait for the lock with `pg_try_advisory_lock` in a loop (no statement left waiting), and keep the
  concurrent-runs test with such a migration in it.
- **Audit events outside the change's transaction** (found 2026-11-22; read, not verified): `AuditService.record`
  writes the event after the change it records, in its own transaction. Data-returning reads fail closed (invariant
  10), but an admin or sharing action whose audit write fails stays committed with no event (counted in
  `AUDIT_ERRORS`, logged). First: list which actions that covers. If they must be all-or-nothing, the fix is the repo
  method taking the audit event into its own transaction (as `transition` takes `outbox`), not a unit of work
  (ADR 21: one transition, one transaction).
- **Audit retention** (reviewed 2026-11-22; read, not verified). The pruning itself is the usual approach (~13
  months, monthly partitions dropped whole, ADR 46; append-only; batched purge).
  1. **Soon (security classes 16, 17):** the app role has plain `DELETE` on `audit_events`
     (`migrations/013_audit_partitions.sql:135`), so a compromised API or worker could delete any audit row, today's
     included. Fix: revoke `DELETE` from `giodat_app`; purge only through a `SECURITY DEFINER` function that refuses
     rows younger than the retention (as the partition drop already does). First reproduce: delete a fresh audit row as
     `giodat_app`.
  2. Before outside customers, or when a contract asks: archive a month to write-once storage (S3 Object Lock) before
     dropping it; legal hold per tenant; retention per tenant; export or streaming to the customer's tools.
  Unchecked: how a user purge treats their audit rows under GDPR erasure (`actor_id` kept or pseudonymised, as
  billing seats are).
- **Usage metering for billing** (ADR 53, 62): the first real close runs on 4 December (check kind's frozen November
  and the `file` provider's report then); until then adjustments, the push and the download have no stack test
  (closing a month on a stack freezes it for good); a real billing provider (one adapter behind `BillingProvider`).
- **Design review, 2026-11-19** (`docs/DESIGN_REVIEW_2026-11-19.md`), in its suggested order:
  1. Now: done 2026-11-23 (item 5): `HousekeepingNotCompleting` (no run with every job done for 3 hours) and
     `HousekeepingJobFailing` (a job failing 3 times in 3 hours), RUNBOOK "Housekeeping not completing".
  2. Before outside customers: the tenant-isolation test, done 2026-11-23 (`tests/unit/test_tenant_isolation.py`: every
     repository method taking a tenant or a list of ids, asked as another tenant, finds nothing; a new one fails until
     it is checked; row-level security later if wanted). Production's target decided 2026-11-23: Kubernetes, kind's
     manifests its base, compose shrinking to what kind can't do (ADR 63).
  3. Before connectors or bulk import: pipeline fairness. More partitions done 2026-11-23 (12 a topic, from
     `kafka/access.json`, compose and kind alike): the ceiling a stage's workers can scale to; with one worker per
     stage (today) a stage still handles one file at a time, and a bulk upload still spreads over every partition,
     so fairness itself comes with the next step. Left, the user's choice to wait for connectors: scale the stages'
     workers, and a per-tenant in-flight cap at the relay or a bulk lane.
  4. When load is planned: measure Postgres's ceiling on the read path (batched audit writes only if needed); search
     quality alongside, once real documents exist.
  Smaller: encryption at rest and per-tenant keys, tenant export.
- **Search quality:** `make search-eval` (12 docs EN/DE, 22 queries). Baseline 2026-11-03 (kind the same), hit@1
  keyword 55% / vector 86% / hybrid 82%; cross-lingual 0 / 50 / 50%. Hybrid trails vector alone (RRF gives a wrong
  keyword match equal weight), and "Wie viele Urlaubstage habe ich?" misses the English leave policy in every mode.
  Grow the corpus with real documents before tuning fusion weights.
- **Artifacts in their own bucket** (parked behind the no-network sandbox): the extract worker's storage key can write
  all of `uploads-clean`, so a worker compromise could replace a scanned file that others download. With an
  `uploads-artifacts` bucket it would only read clean files. Touches the API's dedupe copy, index, deleter and existing
  artifacts (move, or read both during a transition).
- **Security follow-ups from the 2026-11-11 audit:** Renovate is configured but no bot runs it on the local Gitea, so
  nothing proposes updates. The admin consoles' CSP (`form-action 'self'`) hasn't been run against SSO: a no-JS form
  POST redirecting to the IdP would be blocked. Exact-version images without a digest (TEI, Jaeger, Elasticsearch, the
  exporter) are pinned by version only.
- **The isolated CI runner** (`deploy/ci-runner`, ADR 39): written, not built or tested (the user's decision): build
  the VM, make Gitea reachable from its network, run `runner-loop.sh`, then retire the dev VM's two runners. If
  `ci.yml`'s GitHub action clones keep breaking (one run in six): mirror the actions in Gitea
  (`DEFAULT_ACTIONS_URL = self`). Compose-only meanwhile: CI's `e2e.yml`.
- **Terraform on kind:** OpenBao's lab shortcuts (one unseal key on disk, the root token in use; production:
  auto-unseal and the IdP).
- **Production deployment config** (Kubernetes, ADR 63: an overlay on `deploy/k8s`, the provider undecided):
  practised on the kind lab, not a production deployment. Still needed: production's overlay; the extract
  sandbox with no network and gVisor (`runsc`) or Firecracker; secrets from a secret store; the README "Production
  swaps" (JWKS/RS256 auth, S3 with bucket notifications instead of SeaweedFS + `adapter/`, CDN download domain,
  managed Kafka/Postgres/ES/Redis); `api-internal` + `operator-web` on an internal network only (invariant 11).

### Deferred until load shows a need

From the design review 2026-11-02 (`docs/DESIGN_REVIEW_2026-11.md`, items 1-8 and 9's tracing done):
- Sharing needs the recipient's prior sign-in (SCIM or invitations); a share change rewrites all of a file's chunks
  (store ACLs per file or batch, if share changes become frequent); search fetches 250 chunks per query to keep pages
  consistent (measure the latency on the real cluster).
- A dedicated index (behind a per-tenant alias) for the few largest tenants, everyone else on the shared routed index
  (`ES_ROUTE_BY_TENANT`). Trigger: one tenant holds over ~10–20% of the chunks, or one shard is much larger/busier
  than the rest (`_cat/shards`, per-shard search latency). Not per-tenant aliases for everyone.

### Ideas, and decided against

- Not built yet: in-browser PDF preview; connectors (Drive/SharePoint/Slack), share links, groups/teams, SCIM,
  retention/legal hold, PII detection, webhooks/API keys, reranker.
- Decided against for now: upload notifications over SSE. Polling is per tab, only while uploads process, batched
  (≤100 ids) and backs off 1.5→10 s; SSE would need Postgres NOTIFY, an async streaming API endpoint, a Next relay and
  a fallback. Revisit only if real polling load shows up.

## Security audits

Latest first; the findings of earlier audits are fixed (their commits named in git).

- **2026-11-20, secret scan of the whole history** before a public mirror (gitleaks v8.28.0, 317 commits at `fe404e5`):
  no secret; five false positives listed with their reasons in `.gitleaksignore`. Not scanned: files never committed.
  Before publishing (not done): no LICENSE yet; never a self-hosted runner on a public repo.
- **2026-11-19, full audit** (all 17 classes, the design pass, `6d24748`, the kind lab checked live): no high or
  medium findings; three low, **open, to fix later** (the user's call):
  1. (anyone, class 17) Requests refused at the edge are invisible: nothing scrapes Traefik, so a flood the edge stops
     (429 per address, 503 in-flight) raises no alert; `IpGuardCutOff` sees only the API's guard. Fix: the Traefik
     chart's Prometheus metrics + ServiceMonitor, an `EdgeRefusingRequests` alert with a rule test.
  2. (retention, class 9) Old Postgres backup generations never expire: CNPG's 7-day retention prunes only the current
     serverName; generation 1 (`giodat-pg`, 109 MB) is still in `pg-backups`, so the terraform README's "restorable for
     the retention (7 days)" is false for older generations. Fix: a RUNBOOK step and the README corrected; deleting
     generation 1 needs the user's OK.
  3. (a compromised upstream, class 14) `openbao/openbao:2.7.2` and `ghcr.io/cloudnative-pg/pgbouncer:1.25.1` (in a
     Terraform string, unseen by Renovate) pinned by version only. Fix: digests, and a Renovate regex manager.
  Noted, not a finding: the operator console's CSV export is a GET that writes an audit row.
- **2026-11-11, full audit** (`3165a79`): seven findings (two medium: the deleter trusting a message's content, ADR 49;
  compose publishing every port), all fixed 2026-11-12.
- **2026-11-04, full audit** (`40376e3`): two medium (request bodies buffered before the token check; `iss`/`aud`
  checked only when configured) and three low, all fixed.
- **2026-11-03:** the first audits (classes 1-12): low findings, all fixed (`57d94cd` and that day's commits).
- **Dependency scans**, latest per lock: `package-lock.json` 2026-11-19 (Next 16.4.6): `npm audit --omit=dev` 0
  vulnerabilities; `uv.lock` 2026-11-11 (OpenTelemetry): pip-audit runtime none; `adapter/requirements.txt`: none.
  Re-run: the commands in CLAUDE.md "Security audits".
