# Project status

What has been checked, what hasn't, and what's next. Moved out of CLAUDE.md (2026-11-03) so the
rules there stay short. Entries are history: numbers (test counts, timings) are as of their date.
Update this file when something gets verified, found unverified, or a task opens or closes.

## Verified (2026-11-01; updated 2026-11-03)

2026-11-04 (latest): unit + integration 716 passed on both backends; `make e2e` 30/30, `make web-e2e` 13/13,
`make admin-e2e` 5/5 against the stack rebuilt with the 2026-11-04 audit fixes; a 2 MB unauthenticated POST gets 413.

2026-11-03, end of day: unit + integration 702 passed on both backends; `make e2e` 30/30,
`make web-e2e` 13/13, `make admin-e2e` 5/5 against the rebuilt stack (the stack tests ran before that day's last,
docs-only commits, which changed no image). The entries below are earlier.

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
Consumer lag: Prometheus scrapes `kafka-exporter` (up); `kafka_consumergroup_lag_sum` per `giodat-*` stage group
(named `searchsvc-*` until 2026-11-05); `ConsumerLagHigh` / `KafkaLagUnmonitored` loaded and healthy (`giodat-retrier`
appears once it commits an offset).
CI (2026-11-05): `ci.yml` green on the Gitea runner (`9ad52cb`: python incl. unit + integration on a real
Postgres, javascript, adapter-lock, alerts). The runner (`act_runner` 0.6.1, one job at a time) and Gitea live
outside the repo in `~/gitea/` on the dev VM; Gitea listens on the VM only (`127.0.0.1`), sign-ups off, jobs get
no Docker socket. The workflows are Gitea-specific (the python job reaches its Postgres service by name).
Coverage (2026-11-06, CI floors 85%): the Python service 88.97% (lines + branches, unit + integration on both
repositories; uncovered mostly the CLI, the sandbox child and the real Kafka/S3 adapters, which the stack tests run),
`packages/shared` 91.18% lines / 90.06% branches (every module counted, tested or not).
The extractor over TCP (2026-11-06, DESIGN_LOG 28): unit tests run the service on a Unix socket and on TCP;
in the minikube sandbox (`deploy/k8s`) an extract-worker pod got an extraction over TCP, any other pod timed out,
and from inside the extractor DNS, the API, Postgres and the internet were all blocked. Compose still uses the Unix
socket (`make e2e` 30, web 13, admin 5 on the rebuilt stack).
A local model for ask (2026-11-07, `docker-compose.ollama.yml`, DESIGN_LOG 30): `ministral-3:3b` through Ollama
answers in 12-40 s on this VM (idle), grounded and cited, and says so when the sources don't hold the answer; only
the two APIs reach it (a worker can't resolve `ollama`), it can't reach the internet; the stack tests pass with it
answering (`make e2e` 30, web 13, admin 5).
Behaviour under overload (2026-11-07, `make load-probe`): 400 searches from 5 users over 64 connections answered
186 x 200 and 214 x 429 (96 by the per-user or per-tenant limit, 118 by the per-IP limit), slowest 1.44 s, 429s at p95 0.59 s; 60
questions from 3 users over 30 connections answered 15 x 200 (5 per user, as configured) and 45 x 429 by the per-user or
per-tenant limit, p95 0.29 s; every 429 with Retry-After, no timeout, no 500; `/readyz` ok and a fresh user served afterwards.
Capacity numbers and a soak run wait for a production-like environment.
Behaviour under load (2026-11-06, `make load-ingest`): 600 files (6.2 MB) from 40 users of one tenant, uploaded in
111 s; the backlog drained in 808 s, over STUCK_AFTER_S x MAX_STAGE_ATTEMPTS (300 s with the scaled-down
`docker-compose.load.yml`), and the reconciler classed waiting files as backlog 1,193 times and failed none
(Prometheus, `giodat_reconciler_actions_total`): every file indexed, no duplicates, `used_bytes` equal to the bytes
uploaded, files reported `delayed` while they waited, a sample found by search. Backlog vs lost (`progressed_past`)
holds on the real stack, not only with fake clocks. About 0.7 files/s (5 chunks each) here.
The old `searchsvc_app` role (2026-11-06, migration 012, DESIGN_LOG 29): gone from the compose cluster after the
rebuild (schema at 12); tests prove it holds no rights in a migrated database and that 012 still succeeds while another
database grants it something.
Kubernetes practice sandbox (2026-11-06, `deploy/k8s`, minikube): the whole stack but Prometheus runs in the
cluster and the unchanged stack tests pass against it through port-forwards (`make e2e` 30, web 13, admin 5); the
Ingress exposes the public API and the two public web apps, not the operator console or api-internal. Practice, not
production; not in CI.
Terraform on kind (2026-11-11, `deploy/terraform`, DESIGN_LOG 32): a 3-node kind cluster; Terraform made the
namespace, the credentials (from `TF_VAR_*`) and Traefik, and applied the app from `deploy/k8s/overlays/kind`
(67 objects); `/readyz` "ok" through the Ingress, the operator console not routed; the stack tests passed against it
(`make e2e` 30, web 13, admin 5) and a second plan showed no changes. kind's network plugin enforced the deny
NetworkPolicy. Every credential from `TF_VAR_*` since (the storage keys too, permissions still from
`seaweedfs/s3.json`): the old dev storage key refused, the stack tests green again. Elasticsearch through ECK with
security on (DESIGN_LOG 33): one user per job, checked (no password 401; each user refused outside its job, 403);
the stack tests pass, `reindex` works as the admin user. TLS on its HTTP since (ECK's CA, `ES_CA_CERT`): plain
HTTP and an untrusted CA refused, the stack tests and `reindex` pass over it. Compose's Elasticsearch has security
on too (plain HTTP; the users and roles from the same `es/roles.json`, created by `init-es`): no password 401, each
user refused outside its job (compose's stack tests, and so `e2e.yml`, run with it). Postgres through CloudNativePG
on the kind lab (DESIGN_LOG 34): a primary and a replica; the stack tests pass; failover measured (a graceful pod
delete 183 s, a crash 20 s; data intact, the API recovered by itself). Kafka through Strimzi (DESIGN_LOG 35): Kafka
4.2.1, one KRaft node; the stack tests pass. Hardened (DESIGN_LOG 41): a SCRAM user per service over TLS with
least-privilege ACLs (`kafka/access.json`), SeaweedFS on its own port with write-only rights to its topic; each
refusal checked from inside the pods; the stack tests pass. Compose too, from the same `kafka/access.json`
(`kafka-setup`): the same refusals checked from inside the scan worker's container (port 9092 is reachable there: only
the anonymous ACL guards it), the exporter's describe-only login reports every group's lag, the stack tests pass. Postgres backups (DESIGN_LOG 40): WAL archived continuously, daily base
backups; a restore drill into a new cluster matched the live database (219 files, 654 users, 910 audit events, a
row written after the base backup) in 41 s; a backup that began before archiving worked couldn't be restored. Through
the Barman Cloud plugin since (CNPG 1.31 removes the built-in method): archiving, a base backup and the drill again,
every count equal. Credentials in OpenBao since (DESIGN_LOG 42): ESO makes all 21 Secrets from it (synced),
Terraform's state holds none of them (checked: 0 of 19 old values), the stack tests pass, and a rotation made only
in OpenBao reached the pods through ESO and Reloader in 12 s with the old password refused. Every credential since rotated
(the stack tests passed after). Terraform's state since in a versioned, locked S3 bucket of its own (DESIGN_LOG
43): migrated (23 resources, the plan unchanged), a concurrent run refused by the lock. Redis on kind is Valkey with a password (DESIGN_LOG 44): no password refused,
the stack tests pass, a rotation reaches it and its clients. SeaweedFS on kind through the official chart (DESIGN_LOG 45): data copied and
verified, the stack tests pass, uploads finalized by events, a fresh backup restored in the drill. Open: the old
store's claim `data-seaweedfs-0` (kept as the fallback; delete with the user's OK). The kind lab: practice, not
production; not in CI.
`e2e.yml` green (2026-11-06, `2079f95`, run by hand): API e2e 30, web 13, admin 5, about 9 minutes, then on a
second runner in host mode on the dev VM (label `vm-host`). Since 2026-11-11 both workflows ask for the isolated
runner VM's labels instead (`e2e-vm`, `ubuntu-latest`; `deploy/ci-runner`, DESIGN_LOG 39), which isn't built yet:
until it is, their jobs wait (not run on Gitea since, the user's decision). `e2e.yml` then runs its own stack
(project `giodat-ci`) instead of borrowing the dev stack; it fetches
nothing from GitHub (marketplace actions hung on this network). `ci.yml`'s container jobs still clone their actions
from GitHub: one run in six failed on a broken transfer (re-run passes).
Per-service credentials (2026-11-03): unit + integration pass as the `searchsvc_app` role; `make e2e` and
`make web-e2e` pass against the stack with the scoped SeaweedFS identities.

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
  Several Next instances share refreshes through Redis (`REDIS_URL`, DESIGN_LOG 38). Checked 2026-11-11: two web
  instances behind a round-robin nginx (no affinity), the mock provider (120 s tokens, rotating refresh tokens), a
  real browser signed in by SSO firing 12 parallel requests at each of two rotations, served by both instances: all
  200, one refresh request per rotation (2), signed in throughout, no refresh warnings. The control without
  `REDIS_URL`: 6 refresh requests, 18 refused as reused, signed out at the second rotation. (nginx note: an upstream
  needs a shared `zone`, or each worker round-robins from the first server.) Repeatable: `make oidc-refresh-check`
  (`tests/e2e/oidc_refresh/`; switches compose for ~4 minutes, then back). Sticky sessions
  (`deploy/edge-nginx.conf`) are only the fallback while Redis is down. Check against the mock-provider overlay first, then your IdP.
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
- The embedder's model download breaks on this network: a fresh `embeddings-models` volume needs the model fetched
  by hand (RUNBOOK "Embedding service down"). Workflows not linted with `actionlint`.
- OCR in the sandbox (`SandboxedOcr`): `make e2e` passed against the rebuilt stack (its facet test goes through OCR);
  the real-tesseract unit test skips where tesseract isn't installed (it isn't on the dev host).
- The `extractor` container (no network, Unix socket): `make e2e` (30/30) and `make web-e2e` pass against the rebuilt
  stack with `--concurrency 1`. Sharing one extractor between scaled extract workers (`--concurrency N`, "busy" →
  retried) is unit-tested only.

## Open items / next steps

### Decisions pending

1. The cross-database migrate race (DESIGN_LOG 29): two databases of one cluster migrating at the same moment can
   race on 008's role check (a rerun passes). Accept it as a known limit, or serialise migrations across the
   cluster (a cluster-wide advisory lock)?

The platform decisions were settled on 2026-11-05 (DESIGN_LOG 26). Before going public the user checks the name's
trademarks and registers a domain; whether "asset" replaces "file" is decided with the first DAM spec.

Fact for planning: `tenants.keep_versions` defaults to 20 old versions per file; 0 keeps none (only the current
version); there is no "unlimited" value.

### Tasks

- **Terraform on kind, next steps (DESIGN_LOG 32):** the shared services through operators or official charts, as
  agreed: Redis and SeaweedFS. Postgres backups outside the cluster. Remote state (a local S3
  bucket).
- **Production deployment config (not started; target platform undecided: Kubernetes/Helm, ECS, …):** the repo
  has only the dev compose file and the untested `deploy/edge-nginx.conf`. Needed: manifests per service carrying the
  per-service credentials and env split from compose; the extract sandbox with no network and gVisor (`runsc`) or
  Firecracker; secrets from a secret store (not env files); the README "Production swaps" (JWKS/RS256 auth, S3 with
  bucket notifications instead of SeaweedFS + `adapter/`, CDN download domain, managed Kafka/Postgres/ES/Redis);
  `migrate` as a pre-deploy job; `api-internal` + `operator-web` on an internal network only (invariant 11).
- **Runbook gaps** (`docs/RUNBOOK.md` "Gaps"): no orphaned-object sweep, no retry-a-failed-file or DLQ-replay command.
- **Search quality:** `make search-eval` (12 docs EN/DE, 22 queries). Baseline 2026-11-03, hit@1 keyword 55% / vector
  86% / hybrid 82%; cross-lingual 0 / 50 / 50%. Open: hybrid trails vector alone (RRF gives a wrong keyword match
  equal weight), and "Wie viele Urlaubstage habe ich?" misses the English leave policy in every mode. Grow the
  corpus with real documents before tuning fusion weights.
- **Artifacts in their own bucket** (parked behind the no-network sandbox): the extract worker's storage key can write
  all of `uploads-clean`, so a worker compromise could replace a scanned file that others download. With an
  `uploads-artifacts` bucket it would only read clean files. Touches the API's dedupe copy, index, deleter and existing
  artifacts (move, or read both during a transition).
- **Answers carry Markdown** (a local model writes `**bold**`): the web app renders answers as text (security
  class 10), so the asterisks show. Ask for plain text in the system prompt, or strip the markup before display.
- **The isolated CI runner** (`deploy/ci-runner`, DESIGN_LOG 39): written, not built or tested (the user's
  decision): build the VM, make Gitea reachable from its network, run `runner-loop.sh`, then retire the dev VM's two
  runners (the README says how). If `ci.yml`'s GitHub action clones keep breaking: mirror the actions in Gitea
  (`DEFAULT_ACTIONS_URL = self`).

### Deferred until load shows a need

From the design review 2026-11-02 (`docs/DESIGN_REVIEW_2026-11.md`; items 1, 2, 3, 5 and 8 are done):

- 4: partition the audit log. 6: PgBouncer / a read replica. 7 is done (shared identity invalidation, purge as a
  job, the Redis refresh cache: DESIGN_LOG 36-38).
- 9, smaller points: distributed tracing (OpenTelemetry; trace ids exist in logs and messages only); sharing
  needs the recipient's prior sign-in (SCIM or invitations, see the product ideas); a share change rewrites all of a
  file's chunks (store ACLs per file or batch, if share changes become frequent); search fetches 250 chunks per
  query to keep pages consistent (measure the latency on the real cluster).
- A dedicated index (behind a per-tenant alias) for the few largest tenants, everyone else on the shared routed
  index (`ES_ROUTE_BY_TENANT`). Trigger: one tenant holds over ~10–20% of the chunks, or one shard is much
  larger/busier than the rest (`_cat/shards`, per-shard search latency). Not per-tenant aliases for everyone
  (cluster metadata grows with tenants).

### Ideas, and decided against

- Not built yet: in-browser PDF preview; connectors (Drive/SharePoint/Slack), share links, groups/teams, SCIM,
  retention/legal hold, PII detection, webhooks/API keys, usage metering, reranker.
- Decided against for now: upload notifications over SSE. Polling is per tab, only while uploads process,
  batched (≤100 ids) and backs off 1.5→10 s; SSE would need Postgres NOTIFY, an async streaming API endpoint,
  a Next relay and a fallback. Revisit only if real polling load shows up.

## Security audits

- Dependency scan (2026-11-06, `uv.lock` added pytest-cov 7.1.0 and coverage 7.17.2, dev only): pip-audit, runtime
  and dev: none.
- Dependency scan (2026-11-05, the rename changed both locks' project names, no version): Python none; npm only
  the known `postcss` 8.4.31 via Next 15 (`next` is listed through it), as on 2026-11-04.
- 2026-11-04, full audit (all 12 classes, whole repo at `40376e3`, the running stack probed: the download proxy,
  both web apps, `/_next/image`, SeaweedFS): two medium and three low findings, all fixed. 1 (medium, anyone):
  the API buffered request bodies of any size before the token check (64 MiB read unauthenticated): now 413
  over 1 MiB, declared or streamed. 2 (medium, config): `iss` / `aud` were checked only when configured and the
  README said always: a JWKS URL now needs `JWT_ISSUER` and `JWT_AUDIENCE`. 3 (low, IdP-signed claims only): ids
  with a trailing newline passed `re.match` (`fullmatch` at six sites). 4 (low): the prompt fence missed
  invisible characters inside a tag (`<\u200b/source>`). 5 (low, defense in depth): `SearchService` without a
  directory skipped the access re-check; the directory is now required. Clean: classes 1, 4-7, 9, 10, 12 (class 5:
  SeaweedFS refuses an uploader-added checksum field). Noted, not changed: `batch_status` repeats `file_access`'s
  rules inline. Dependencies: Python none; npm `postcss` 8.4.31 (bundled by Next 15) now has 4 advisories (2 high,
  2 moderate: source-map file read, `</style>` XSS), still build-time only on our own CSS; the fix is Next 16.
- 2026-11-03: seven classes (path traversal, access control, authentication, SSRF, file upload, OS command
  injection, SQL injection): 3 low findings, all fixed (`57d94cd`). Classes 8-12 (resource exhaustion, deletion,
  XSS, prompt injection, secrets/errors) were added afterwards; the repo audits that day found and fixed issues
  in 8 and 9 (quota bypass via dead versions, oversized chunks, quarantine without expiry); 10 and 11 were
  checked clean; 12 was audited the same day: one low finding, fixed (secrets in `Settings`' `repr`).
- Dependency scan (2026-11-03): `pip-audit` on `uv export` (runtime + dev) and `adapter/requirements.txt`: none.
  `npm audit`: `next-auth` beta.25 → beta.32 (`@auth/core` 0.41.3) for its email-provider / `getToken()` advisories
  (neither used here). Left open, not exploitable here: `postcss` (high) bundled by Next 15 (8.4.31): build-time,
  only our own CSS; the fix is Next 16 (major). Dev-only moderates (`minimatch` ReDoS via eslint, typescript-eslint,
  openapi-typescript): tooling over our own files. Re-run: the commands in CLAUDE.md "Security audits".
- Dependency scan (2026-11-11, `@redis/client` 6.3.1 added to `packages/shared`): `npm audit --omit=dev`: nothing new,
  the same two (`postcss` high via `next` 15, `next` moderate through it), left open as above. Python locks unchanged.
