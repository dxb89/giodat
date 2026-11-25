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

**Released:** `v2026.11.0` (2026-11-25, the first release: README "Releasing"), deployed on kind and compose.

**Pushing:** `main` only by the user; `make kind-up` pushes `lab` (the user's standing OK). The Gitea runner on this
machine is stopped (the user's choice; `docker update --restart=always gitea-runner-1 && docker start gitea-runner-1`
undoes it); CI waits for the isolated runner VM (`deploy/ci-runner`), so pushed runs queue.

**Last verified** (2026-11-25, `v2026.11.0`): unit + integration on Postgres (ADR 65); on kind `make kind-e2e` 31, 13,
6 (on the release's code, before its release commit), `make kind-upgrade-drill` from step 1 to step 2 of ADR 70 PASS;
on compose `make e2e` 31, `make web-e2e` 13, `make admin-e2e` 6 on the release tree; the security audit and the
dependency scan ("Security audits"). Older, still standing: `make kind-load-probe` HELD, `make kind-rollout-check` 0
failed, `make kind-restore-drill` every row (2026-11-23). The stack tests need the machine's memory: with about 5 GB free the local model reads its weights from
disk and an ask takes 70-90 s, past web-e2e's 45 s; `make kind-e2e` loads the model first (`kind_warm_model`).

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
- **g:** `migrate` applying a migration while the old code serves isn't exercised (kind runs this tree's schema; a
  drill from a restored previous-schema database would; ADR 69 covers the risks behind it: short lock waits, and the
  drill writes). The drill's `upgrade-drill` tenant stays in the database. A release before 9fb9aeb (2026-11-12)
  can't run on kind.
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

- Whether "asset" replaces "file" is decided with the first DAM spec (ADR 26).

Fact for planning: `tenants.keep_versions` defaults to 20 old versions per file; 0 keeps none (only the current
version); there is no "unlimited" value.

### Tasks

- **Housekeeping, reviewed 2026-11-21** (read, nothing run): its jobs run one after another (`Housekeeper.run_once`),
  on purpose: the usage rollup must finish before the billing close. Left:
  1. Pruning takes at most 500 versions a run (`versions_to_prune`), ~12k a day: a big tenant lowering `keep_versions`
     waits days for its quota back. Raise or loop only if that happens.
- **The migration runner can't build an index CONCURRENTLY** (found 2026-11-23): a `-- migrate: no-transaction`
  `CREATE INDEX CONCURRENTLY` deadlocks with a second runner waiting for the advisory lock (the build waits for the
  waiter's statement, which waits for the build's lock); README and `migrate.py` warn about it. Fix when a large table
  needs one: wait for the lock with `pg_try_advisory_lock` in a loop (no statement left waiting), and keep the
  concurrent-runs test with such a migration in it.
- **Audit retention** (reviewed 2026-11-22; read, not verified). The pruning itself is the usual approach (~13
  months, monthly partitions dropped whole, ADR 46; append-only; batched purge; a 365-day floor Postgres enforces,
  ADR 64). Before outside customers, or when a contract asks: archive a month to write-once storage (S3 Object
  Lock) before dropping it; legal hold per tenant; retention per tenant; export or streaming to the customer's tools.
  Unchecked: how a user purge treats their audit rows under GDPR erasure (`actor_id` kept or pseudonymised, as
  billing seats are).
- **Usage metering for billing** (ADR 53, 62): the first real close runs on 4 December (check kind's frozen November
  and the `file` provider's report then); until then adjustments, the push and the download have no stack test
  (closing a month on a stack freezes it for good); a real billing provider (one adapter behind `BillingProvider`).
- **Design review, 2026-11-19** (`docs/DESIGN_REVIEW_2026-11-19.md`; its "now" and "before outside customers" steps
  done 2026-11-23: the housekeeping alerts, the tenant-isolation test, ADR 63), left, each waiting for its trigger:
  1. Before connectors or bulk import (fairness): 12 partitions a topic since 2026-11-23, the ceiling a stage's
     workers can scale to; with one worker per stage a stage still handles one file at a time and a bulk upload
     spreads over every partition. Next: scale the stages' workers, and a per-tenant in-flight cap at the relay or a
     bulk lane.
  2. Smaller: encryption at rest and per-tenant keys; tenant export; row-level security behind the isolation test.
- **Search quality:** `make search-eval` (12 docs EN/DE, 22 queries). Baseline 2026-11-03 (kind the same), hit@1
  keyword 55% / vector 86% / hybrid 82%; cross-lingual 0 / 50 / 50%. Hybrid trails vector alone (RRF gives a wrong
  keyword match equal weight), and "Wie viele Urlaubstage habe ich?" misses the English leave policy in every mode.
  Grow the corpus with real documents before tuning fusion weights.
- **Artifacts in their own bucket** (ADR 70, 71; steps 1 and 2 of 3 done 2026-11-25): the extract worker's code no longer
  writes `uploads-clean`; its key still may until step 3 (a rollout or rollback still runs step-1 pods that do). Old
  artifacts still in the clean bucket are read from there until moved. Left:
  - on every deployment, once step 2 runs there (earlier, step-1 pods still write clean copies): `admin
    move-artifacts` (RUNBOOK "Moving the old artifacts", its own `artifacts-move` identity; on kind its OpenBao
    secret comes from `deploy/openbao/seed.py`, run before the deploy that adds it). Done 2026-11-25 on kind
    (1,617 moved and 175 duplicates removed; after the upgrade drill's step-1 pods, 21 more duplicates; then nothing
    left) and compose (3,475 moved, 33 duplicates; then nothing left). Again on any deployment still to get step 2;
  - 3. (contract) once that ran everywhere and is released: take `Write:uploads-clean` from the `extract` identity
    (the security gain) and `Read:uploads-clean` from the `index` identity; drop the clean bucket from
    `artifacts.py`'s reads and deletes (`discard` then is `delete`) and `move_old` with `admin move-artifacts`;
    remove the `artifacts-move` identity everywhere: `seaweedfs/s3.json`, compose's tools service, the base's
    CronJob, Secret and service account, the kind overlay's patches (the Secret's delete, the CronJob pattern, its
    REDIS_URL) and NetworkPolicy entries (its egress policy, the storage ingress and the egress deny-list); the
    RUNBOOK's "Moving the old artifacts", README's "older releases" texts (configuration, credentials, the CLI line);
    and the tests that pin step 2 (`test_deploy_config.py`'s identity and roles, `test_runbook_tools.py`'s
    move-artifacts line, `test_artifacts.py`'s fallback and move tests, `test_deploy_config.py`'s
    `test_on_kind_the_artifacts_move_reaches_only_storage_and_dns`), the CLI's usage and help text
    (`giodat/__main__.py`) and the step-2 docstrings (`artifacts.py`, `test_artifacts.py`). OpenBao's seed and
    Terraform read `s3.json`: nothing to change there.
- **Security follow-ups from the 2026-11-11 audit:** Renovate is configured but no bot runs it on the local Gitea, so
  nothing proposes updates. The admin consoles' CSP (`form-action 'self'`) hasn't been run against SSO: a no-JS form
  POST redirecting to the IdP would be blocked. Exact-version images without a digest (TEI, Jaeger, Elasticsearch, the
  exporter) are pinned by version only.
- **The isolated CI runner** (`deploy/ci-runner`, ADR 39): written, not built or tested (the user's decision): build
  the VM, make Gitea reachable from its network, run `runner-loop.sh`, then retire the dev VM's two runners. If
  `ci.yml`'s GitHub action clones keep breaking (one run in six): mirror the actions in Gitea
  (`DEFAULT_ACTIONS_URL = self`). Compose-only meanwhile: CI's `e2e.yml`. Until it runs, no job checks anything:
  the local run is the gate (its unit job has no Docker: the deploy tests' kustomize render skips there until it
  gets the runner's Docker socket or a pinned kustomize binary, ADR 66); the pre-push hook (`make hooks`, `.githooks/pre-push`) checks lint, types and the unit
  tests before main is pushed, if installed.
- **Small follow-ups found by the reviews, 2026-11-23/24** (none urgent):
  1. The migrate Job's init container skips `db-roles` on an image without it (`shortcut:`, ADR 67): remove it once
     no release before ADR 67 can be deployed (the upgrade drill's `PREVIOUS` past it).
  2. `db-roles`: two runs at once could fail on `duplicate_object` (a retry covers it: one Job, compose's one
     service); 011's `EXCEPTION WHEN duplicate_object` guard would make it quiet. It sends passwords in the
     statement text (as db-login did; `log_statement` is off): a SCRAM verifier would keep them out of any log.
  3. `make kind-upgrade-drill` can fail on this machine's memory: 4 of 8601 requests timed out within one second
     while every pod rolled (2026-11-24, ~7 GB free); the rerun passed with none.
  4. `make kind-e2e` straight after `make kind-up` failed the browser suite twice on 2026-11-24 while pods were still
     starting (the suite alone, minutes later, passed all 13). Since 2026-11-25 it forwards only once every Deployment has
     stayed rolled out for 90 s (`kind_settled`); the suspected cause, a second rollout after a refreshed Secret, was
     never caught in the act: if the browser suite fails right after a deploy again, look elsewhere too.
- **Production readiness, from a review of the docs** (2026-11-24; read, not verified). What a team running this
  for customers would have that it doesn't, most urgent first:
  1. **The files themselves have no backup.** Postgres has WAL archiving, a 5-minute RPO and a rehearsed restore;
     the object storage (uploaded files, artifacts) has no versioning, replication or backup, and the RUNBOOK covers
     storage *down*, not *lost*. Common practice: bucket versioning plus a copy in another failure domain (S3:
     versioning + replication; object lock where contracts ask), a RUNBOOK section and a restore drill like
     Postgres's. README's recovery targets should then name storage too.
  2. **Alerts reach no person.** Alertmanager mails everything to the lab's Mailpit (`deploy/terraform/monitoring.tf`);
     the 16 `severity: page` rules and the Watchdog dead man's switch go nowhere. Production: a pager receiver for
     `page`, the Watchdog to an outside dead man's switch, email/chat for the rest.
  2b. **A secret that stops syncing is silent** (found 2026-11-25): ESO couldn't render `seaweedfs-identities` for
     ~9 hours (an identity name with a hyphen broke its template; fixed) and the cluster kept the old Secret: the
     storage gateway never learned the new key, extract kept its old rights (which step 2 then chose to keep until
     step 3 anyway), and nothing alerted. Alert
     on ESO's `externalsecret_status_condition{condition="Ready",status="False"}` (it exports it), with a RUNBOOK
     entry; the same holds for production's secret store.
  2c. **Rotating a Kafka user's password has no procedure** (found 2026-11-25, writing the security runbook): the
     RUNBOOK's "Rotating credentials" covers every other credential. Kind: Strimzi's KafkaUser (a new Secret);
     compose: `kafka/access.json` and `kafka-setup`. Write and time it like the others. Also: alerts' `runbook_url` is
     a repo path; production's receivers should link the rendered page.
  4. **No security or incident process:** no `SECURITY.md` (how to report a vulnerability, what we answer and when),
     nothing on severities, who is told, customer communication or postmortems. The security alerts fire into it.
  6. **Privacy and data protection undocumented:** what personal data is held and how long for each kind, data
     subjects' requests (purge exists; audit rows under erasure are open, "Audit retention"), and subprocessors:
     with `LLM_BACKEND=anthropic` document text goes to Anthropic. Customers' DPAs ask for all of it.
  7. **Smaller:** encryption at rest not stated to readers (security class 15 says to state what isn't encrypted;
     "Design review" 2 has the work); the quarantine's 30-day expiry unverified (README "Known limitations"); credential
     rotation has procedures but no schedule or leaver policy (RUNBOOK "Rotating credentials").
- **A scheduled dependency scan** (found 2026-11-23): the scan runs only when a lock changes or with an audit, and
  no bot runs Renovate, so a new CVE in an unchanged dependency goes unseen. Weekly on the CI runner once it runs;
  until then by hand, weekly, results under "Security audits".
- **Gaps against the target load** (README "Target load", agreed 2026-11-23):
  1. Embedding on CPU, ~7 chunks/s (~0.35 files/s at ~20 chunks a file), is below even the 1 file/s average:
     production needs the embeddings service's GPU image (same model, no reindex) or the backlog grows.
  2. Searches under load take 8-10 s on kind against a p95 of 1 s: the lab on one machine, but no capacity test
     on a production-like environment exists yet ("Load tests"). That test also measures Postgres's ceiling on the
     read path (design review 2026-11-19; batched audit writes only if needed).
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

Latest first; the findings of earlier audits are fixed (their commits named in git), unless listed as open.

- **2026-11-25, full audit before v2026.11.0** (all 17 classes, the design pass over the 107 commits since
  `6d24748`, tree `507ad80`; the kind lab not checked live: compose held the machine, the overlay's policies checked
  statically by the deploy tests): no high or medium findings; four low, open:
  1. (classes 12, 17) a Secret ESO stops syncing is silent: Tasks "Production readiness" 2b;
  2. (class 16) the extract key keeps `Write:uploads-clean`, and the `artifacts-move` key can overwrite files there
     (SeaweedFS has no delete-only right), until ADR 70's step 3: Tasks "Artifacts in their own bucket";
  3. (classes 12, 17) no procedure for rotating a Kafka user's password: Tasks "Production readiness" 2c;
  4. (class 16) release tags aren't signed: a tag pushed by anyone with Gitea write access looks like a release.
     Common practice: `git tag -s` (an SSH or GPG key) and a check before deploying; acceptable while Gitea is local
     and the user its only writer.
  Carried from 2026-11-19: backup generation 1 to delete (on or after 2026-11-25 14:40).
  Classes 1, 2, 3, 4, 6, 7, 8, 10, 11, 13, 15: checked, nothing found; 5, 9, 14: the known items above and in Tasks
  (the quarantine's expiry unverified; images pinned by version only).

- **2026-11-20, secret scan of the whole history** before a public mirror (gitleaks v8.28.0, 317 commits at `fe404e5`):
  no secret; five false positives listed with their reasons in `.gitleaksignore`. Not scanned: files never committed.
  Before publishing (not done): no LICENSE yet; never a self-hosted runner on a public repo.
- **2026-11-19, full audit** (all 17 classes, the design pass, `6d24748`, the kind lab checked live): no high or
  medium findings; three low: 1 (the edge's refusals unalerted: Traefik scraped, `EdgeRefusingRequests`) and 3
  (`openbao` and `pgbouncer` by digest, Renovate's regex manager for Terraform strings) fixed 2026-11-23; left:
  2. (retention, class 9) Old Postgres backup generations never expire (CNPG prunes only the current one): the
     RUNBOOK step and the README's correction done 2026-11-23. Left: delete generation 1 (`giodat-pg`, the user's
     OK given) on or after 2026-11-25 14:40, when generation 2's oldest base backup (2026-11-18 14:40) passes the
     7-day retention; deleting it sooner shortens the restorable window.
  Noted, not a finding: the operator console's CSV export is a GET that writes an audit row.
- **2026-11-11, full audit** (`3165a79`): seven findings (two medium: the deleter trusting a message's content, ADR 49;
  compose publishing every port), all fixed 2026-11-12.
- **2026-11-04, full audit** (`40376e3`): two medium (request bodies buffered before the token check; `iss`/`aud`
  checked only when configured) and three low, all fixed.
- **2026-11-03:** the first audits (classes 1-12): low findings, all fixed (`57d94cd` and that day's commits).
- **Dependency scans**, latest 2026-11-25 (all three locks, before v2026.11.0): `npm audit --omit=dev` 0 vulnerabilities; pip-audit of
  `uv.lock`'s runtime dependencies and of `adapter/requirements.txt`: none.
  Re-run: the commands in CLAUDE.md "Security audits".
