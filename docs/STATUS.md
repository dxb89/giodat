# Project status

What has been checked, what hasn't, and what's next. Moved out of CLAUDE.md (2026-11-03) so the
rules there stay short. Entries are history: numbers (test counts, timings) are as of their date.
Update this file when something gets verified, found unverified, or a task opens or closes.

## Current state (2026-11-18)

Nothing in flight. **Kind is the dev stack** (ADR 56): `AUTO_APPROVE=1 make kind-up` deploys this tree (Argo CD
syncs Gitea's `lab` branch), `make kind-e2e` runs the stack tests; compose is the second stack (its own features, CI,
before a release). **One stack at a time** (the machine can't hold both): `docker stop lab-control-plane lab-worker
lab-worker2` before `make up`, `docker compose stop` before kind. A new machine: `deploy/terraform/SETUP.md`; after a
reboot: its "Daily use" (OpenBao must be unsealed before any kind work). Last verified on e383cb7: `make kind-e2e` 31,
13, 6, `make kind-rollout-check` 0 failed; Postgres's primary is `giodat-pg-2` since a failover on 2026-11-18.
**Pushing:** `main` only by the user; `make kind-up` pushes `lab` (the user's standing OK). The Gitea runner on this
machine is stopped (the user's choice); CI waits for the isolated runner VM (`deploy/ci-runner`), so pushed runs queue.

**Next.js 16: DONE 2026-11-19.** Both web apps on Next 16.4.6 (from 15.5.28), whose PostCSS (8.5.23) closes the four
advisories Next 15's bundled one carried: `npm audit --omit=dev` 0 vulnerabilities (2 before). `middleware.ts` is
`proxy.ts` in both apps (Next 16's name; it always runs on the Node.js runtime, which invariant 15 needs: the
`runtime` setting is gone, a deploy test pins it). next-auth 5.0.0-beta.32 already supports 16; the pages already
awaited `params`/`searchParams`/`headers()`; builds use Turbopack (16's default) and still emit the standalone server.
Verified: `make web-test`, both production builds, `make kind-up`, `make kind-e2e` 31, 13, 6, and with SSO on
(`TF_VAR_sso=true`) `make kind-oidc-refresh-check`: signed in, every burst 200 on both pods, 2 refresh requests for 2
rotations, 0 failures; back on the dev login after. Compose (2026-11-19, `e2e.yml`'s steps by hand in the
`giodat-dev` project: its runner VM isn't built and this machine's runner is stopped, so the job can't run on Gitea):
`docker compose up -d --build`, the four waits, API e2e 31, web 13 (1 flaky: the session-expiry test passed on
Playwright's CI retry), admin 6. That test (`session.spec.ts`, "login expiring mid-upload pauses it") was the test's
own race, fixed 2026-11-19: Auth.js renews the session cookie on every response (Next's prefetches of /search, /ask,
/shared too: seen), so one still on its way when the test cleared the cookies signed the page in again. The test now
holds one such response on purpose (the race on every run: the old way fails 5 of 5) and expires the login only with
nothing on the wire (new requests wait at a gate, sent ones finish, then the cookies go): 10 of 10 alone, the browser
suite 13 of 13 twice through `make kind-e2e`. The product was never at fault: a real expiry is refused server-side.

**The fresh-cluster walk (2026-11-18):** the lab's cluster deleted and built again by `deploy/terraform/SETUP.md`
Parts 6, 8-11 (OpenBao, the state, Gitea and the backups store kept). Found and fixed: the seed pod's chmod on the
volumes' root-owned folders; SeaweedFS (Terraform) waiting for the `kafka` name that only the app (Argo) made: the
alias is Terraform's now; the setup Jobs as PreSync hooks waiting for their service accounts, which the sync makes:
now Sync hooks in wave 1 between what they need (wave 0) and every workload (wave 2), migrations still first; a timed
out first install left a Helm release Terraform didn't know (`helm uninstall`, then again: SETUP's troubleshooting);
Postgres refused to archive into the old cluster's history: each cluster generation archives under its own name now
(`pg_backup_generation`, 2 since), the old one restorable. A stuck Argo operation needs its API's terminate call
(RUNBOOK). After the fixes: Argo synced healthy, `/readyz` ok through the edge, `make kind-e2e` 31, 13, 6 (13 on the
second run: the first failed 3 while the local model and storage warmed up); generation 2's first base backup, then
`make kind-restore-drill` from it (every row, 100 s); `make kind-load-probe` HELD (357 fast 429s; the edge 679 of
1,200); `make kind-rollout-check` 1,590 answered, 0 failed.

## Kind closer to production (2026-11-12 to 2026-11-18)

The user's request: make the kind lab resemble production so it's useful as the dev stack. Each item its own
commit(s), test-first, verified on kind with `make kind-e2e`. Also on kind since: **SSO** (2026-11-12, ADR 57:
`TF_VAR_sso=true`, every app on its issuer, `make kind-oidc-refresh-check` passed: one refresh request per rotation,
signed in across two rotations; the stack tests use the dev login) and **`make kind-load-ingest`** (2026-11-12, held:
600 uploads, the backlog drained in 884 s, every file indexed, `used_bytes` equal to the bytes uploaded, the
reconciler classing waiting files as backlog 1,197 times and failing none).

- **a. Pod Security Admission `restricted`: DONE 2026-11-12** (enforce, warn, audit on `giodat`). Fixed what the
  server's dry run refused: ClamAV as clamav (uid 100, its daemons started directly, no capabilities), Strimzi's
  restricted provider, the Kafka ACL Job's security context, the S3 gateway's logs on emptyDir. The dry run now
  refuses nothing; a deploy test applies the same rules to every pod template in the repo; `make kind-e2e` 31, 13,
  6 (the EICAR scan included).
- **b. One service account per app, no API token: DONE 2026-11-12.** 33 accounts in base/serviceaccounts.yaml
  (each workload its own, automountServiceAccountToken false), `default` set by Terraform
  (kubernetes_default_service_account_v1: it exists in every namespace), the overlay drops the accounts of the
  base workloads it replaces, the Kafka ACL Job mounts none. Running pods with a token: only operator-made ones
  (CNPG's instances and pooler, Strimzi's entity operator and broker); whether Strimzi's broker needs one is a
  follow-up. Deploy test; `make kind-e2e` 31, 13, 6.
- **c1. Default-deny ingress: DONE 2026-11-12** (overlays/kind/networkpolicies.yaml): nothing in `giodat` is
  reached unless allowed; each allow names its callers (api: Traefik and the two customer web apps; api-internal:
  operator-web only; the web apps: Traefik; ClamAV: the scan stage; the embedder: the APIs and the index stage;
  Valkey, the S3 gateway, the pooler, Elasticsearch: the app's pods and the jobs that use them; Postgres: the
  pooler, its instances, CNPG's operator, the APIs' replica reads, migrate and db-login). The metrics policy no
  longer opens port 8000 to everyone. Checked: /readyz ok, Postgres healthy and archiving, Elasticsearch green,
  Prometheus's 13 app targets up, a throwaway pod blocked from ClamAV and api-internal, `make kind-e2e` 31, 13, 6.
- **c2. Default-deny egress for the app's own pods: DONE 2026-11-12.** Every app pod, tool and setup Job may
  reach only DNS, Jaeger and what its role calls (the APIs: Postgres, Kafka, Elasticsearch, the S3 gateway, Valkey,
  the embedder, and outside the cluster the model service, the IdP and HTTPS for Claude's API; the workers the
  same stores plus ClamAV and the extractor; the web apps: the APIs, Valkey, the IdP). Operator-made pods, ClamAV
  (signature updates) and the embedder keep open egress. Checked: /readyz with every dependency, an answer from the
  model service (not degraded), the API blocked from the internet on :80, a worker blocked from the internet,
  `make kind-e2e` 31, 13, 6.
- **e. Two copies of the APIs and web apps: DONE 2026-11-12.** replicas 2, one per node where possible
  (topology spread, ScheduleAnyway), rollouts that never drop below them (maxUnavailable 0, maxSurge 1), a
  PodDisruptionBudget each (minAvailable 1), a 15 s preStop pause (the Service and ingress drop the pod first;
  5 s until the upgrade drill, g).
  `make kind-rollout-check` (traffic through the ingress while all five restart): **before, 24 failed requests
  (502s, timeouts); after, 4,702 answered, 0 failed.** No sticky sessions needed (Valkey shares the web apps'
  refreshes: the user's point, ADR 38; the stale comment is gone). `make kind-e2e` 31, 13, 6.
  **Node-failure drill not run, and why:** Elasticsearch and Kafka are single-node, their budgets allow 0
  disruptions: draining a node blocks on them, stopping one takes search or the pipeline down whatever the web
  tier does. A production finding for k.
- **d. HTTPS at the edge: DONE 2026-11-18** (edge.tf): cert-manager issues and renews the Ingress's certificate
  (api, app, admin.giodat.test) from a lab CA (`giodat-edge` ClusterIssuer); Traefik serves only HTTPS on the one
  mapped port (https://<host>.giodat.test:8088); plain HTTP reaches no app. Verified: all three hosts 200 over
  HTTPS against the lab CA, `make kind-rollout-check` over HTTPS 6,336 answered 0 failed, `make kind-e2e` 31, 13, 6.
  Left (d2): the web apps themselves served under their https origins (AUTH_URL, NEXT_PUBLIC_* and the CSP origins
  are baked for localhost port-forwards, invariant 14; storage and downloads behind their own Ingress hosts): that's
  what would catch secure-cookie and mixed-content bugs; and an HTTP-to-HTTPS redirect (a second port mapping: a
  new cluster).
- **f. The lab's registry and pull-through caches: DONE 2026-11-18** (deploy/registry, kind-registry.sh, 327070f):
  the app's images pushed to the lab's registry and pulled by every pod (Always), as production pulls them;
  docker.io, quay.io, ghcr.io and registry.k8s.io cached (an image's first pull 17 s, the next node's 1.7 s: the
  slow link crossed once). Tags, not per-build digests (with j). The Gitea runner on this machine is stopped (the
  user's choice: its e2e job would start compose beside kind; `docker update --restart=always gitea-runner-1 &&
  docker start gitea-runner-1` undoes it); CI waits for the isolated runner VM.
- **g. An upgrade drill: DONE 2026-11-18** (`make kind-upgrade-drill [PREVIOUS=<ref>]`, ADR 59): back to the
  previous release's images under traffic (signed-in reads), then this tree. With 9fb9aeb (before metering's
  schema): the old code served every read on the new schema; the rollouts dropped requests until two fixes, a 15 s
  pre-stop pause and lenient API liveness (5 s, a startup probe). Then 0 failed of 17,637. A release before
  9fb9aeb (2026-11-12) can't run on kind (Gitea's `main` of 2026-11-07: its adapter ran as root, its API had no
  ES_CA_CERT); the default works from the next release on. Open:
  - `migrate` applying a migration while old code serves isn't exercised (the drill starts on the new schema),
    and the traffic only reads: a database at the previous schema and writing traffic would cover both;
  - readiness drops both API pods when Postgres answers slower than 1 s (a starved node): by design (invariant
    11b), noted;
  - the drill's `upgrade-drill` tenant stays in the database.
- **h. A restore drill: DONE 2026-11-18** (`make kind-restore-drill`): a new CNPG cluster bootstrapped from the store
  outside the cluster alone restored in 60 s with every row (2,099 tenants, 2,635 users, 2,156 files, 2,382
  versions, 6,457 audit events, the same as live); the drill cluster, its volume and its policy removed after.
  Found on the way: the daily backup of 2026-11-17 failed ("instance manager was restarted during backup": the VM's
  suspend); the next day's succeeded. Alerted since 2026-11-18: PostgresBackupFailed, PostgresBackupStale,
  PostgresWalArchivingFailing (CNPG's metrics, scraped on kind).
- **i. Log aggregation: DONE 2026-11-18** (logging.tf): Loki (single binary, 7 days) and Alloy on every node, every
  namespace's pod logs; Grafana's Loki data source. Verified: a request's line found by its X-Request-Id
  (`| json | trace_id=...`); a pod replaced by a rollout still has its 79 lines; 49 apps in 11 namespaces.
- **j. GitOps with Argo CD: DONE 2026-11-18** (argocd.tf, ADR 58): Argo CD deploys Gitea's `lab` branch
  (`lab` may be pushed without asking, `main` only by the user; `make kind-up` pushes `lab`: this tree + a write-back
  commit pinning the image
  digests), auto-sync with prune and self-heal, the setup Jobs as hooks (migrate PreSync). Found: kube-proxy's
  iptables syncs failed past ~300 NAT rules in rootless Docker; now nftables mode.
- **k. Kafka and Elasticsearch on three nodes each: TRIED AND REVERTED 2026-11-18** (ADR 60): it worked
  (quorums of 3, every partition in sync, the index with a replica), but this machine's 6 CPUs can't run it with
  the local model during the stack tests (the ask and version tests failed on time, twice); back to one node each,
  the user's choice. Needs a bigger machine (or the model elsewhere). Kept: ES's free-space watermarks, the index's
  auto_expand_replicas, kind-up's Docker 29 cleanup, kind-limits in MiB. Postgres failed over to giodat-pg-2 on the
  way (the API server starved by an ordering mistake): healthy, the replica giodat-pg-1.

## Verified (2026-11-01; updated 2026-11-11)

2026-11-11 (latest): unit + integration 988 passed, 9 skipped (tools absent here, e.g. tesseract) on both backends;
`make e2e` 31, `make web-e2e` 13, `make admin-e2e` 5 on the rebuilt compose stack (PgBouncer, Jaeger: 66 of 71 recent pipeline
traces hold all four stages) and on the kind lab (below).

2026-11-04: unit + integration 716 passed on both backends; `make e2e` 30/30, `make web-e2e` 13/13,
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
The extractor over TCP (2026-11-06, ADR 28): unit tests run the service on a Unix socket and on TCP;
in the minikube sandbox (`deploy/k8s`) an extract-worker pod got an extraction over TCP, any other pod timed out,
and from inside the extractor DNS, the API, Postgres and the internet were all blocked. Compose still uses the Unix
socket (`make e2e` 30, web 13, admin 5 on the rebuilt stack).
A local model for ask (2026-11-07, `docker-compose.ollama.yml`, ADR 30): `ministral-3:3b` through Ollama
answers in 12-40 s on this VM (idle), grounded and cited, and says so when the sources don't hold the answer; only
the two APIs reach it (a worker can't resolve `ollama`), it can't reach the internet; the stack tests pass with it
answering (`make e2e` 30, web 13, admin 5).
Behaviour under overload (2026-11-07, `make load-probe`): 400 searches from 5 users over 64 connections answered
186 x 200 and 214 x 429 (96 by the per-user or per-tenant limit, 118 by the per-IP limit), slowest 1.44 s, 429s at p95 0.59 s; 60
questions from 3 users over 30 connections answered 15 x 200 (5 per user, as configured) and 45 x 429 by the per-user or
per-tenant limit, p95 0.29 s; every 429 with Retry-After, no timeout, no 500; `/readyz` ok and a fresh user served afterwards.
On kind (2026-11-18): the probe first broke the API instead: 64 connections through a port-forward pin one pod,
its `/healthz` queued behind the busy worker threads, the 5 s liveness check failed and the kubelet restarted a pod
that was only busy (72 connection errors, the ask part never ran). `/healthz` now answers on the event loop (a unit
test fills every worker thread). Then the search burst never reached a user's limit: kind's searches took 8-10 s
under load, so each user's bucket refilled faster than it was spent (5 users, 13 connections each); the burst now
puts 32 connections on each of 2 users, past the burst of 30. Through the edge (`make kind-load-probe`: HTTPS,
Traefik, both API replicas): HELD, 310 fast 429s (search 135 x 200 at p95 7.2 s, 265 x 429; ask 2 answered, 13
quoted while the model was busy, 45 x 429), no restart, recovered. Through the port-forward (one pod): one search at
10.03 s against the 10 s budget, a measure of one pod, not what users meet. The edge's own limits since (Traefik middlewares,
ADR 61): 1,200 `/healthz` over 100 connections -> 673 rejected by Traefik itself, 527 x 200, nothing else; the
app's probe through them HELD (335 fast 429s).
Capacity numbers and a soak run wait for a production-like environment.
Behaviour under load (2026-11-06, `make load-ingest`): 600 files (6.2 MB) from 40 users of one tenant, uploaded in
111 s; the backlog drained in 808 s, over STUCK_AFTER_S x MAX_STAGE_ATTEMPTS (300 s with the scaled-down
`docker-compose.load.yml`), and the reconciler classed waiting files as backlog 1,193 times and failed none
(Prometheus, `giodat_reconciler_actions_total`): every file indexed, no duplicates, `used_bytes` equal to the bytes
uploaded, files reported `delayed` while they waited, a sample found by search. Backlog vs lost (`progressed_past`)
holds on the real stack, not only with fake clocks. About 0.7 files/s (5 chunks each) here.
The old `searchsvc_app` role (2026-11-06, migration 012, ADR 29): gone from the compose cluster after the
rebuild (schema at 12); tests prove it holds no rights in a migrated database and that 012 still succeeds while another
database grants it something.
Kubernetes practice sandbox (2026-11-06, `deploy/k8s`, minikube): the whole stack but Prometheus runs in the
cluster and the unchanged stack tests pass against it through port-forwards (`make e2e` 30, web 13, admin 5); the
Ingress exposes the public API and the two public web apps, not the operator console or api-internal. Practice, not
production; not in CI.
Terraform on kind (2026-11-11, `deploy/terraform`, ADR 32-45): practice, not production; not in CI. Where each
piece stands (each step ended with the stack tests passing on the cluster: `make e2e` 31, web 13, admin 5):
- **The cluster:** 3 kind nodes; Terraform applied the app from `deploy/k8s/overlays/kind` (Argo CD since 2026-11-18); Traefik's Ingress serves
  the public API and the two public web apps (the operator console and `api-internal` not routed); kind's network
  plugin enforces the NetworkPolicies.
- **Elasticsearch** through ECK (ADR 33): security and TLS on, one user per job (no password 401, each user
  refused outside its job); `reindex` works as the admin user. Compose's Elasticsearch has security on too (plain
  HTTP, the same `es/roles.json`).
- **Postgres** through CloudNativePG (ADR 34): a primary and a replica; failover measured (graceful 183 s, a
  crash 20 s, data intact). Backups through the Barman Cloud plugin (ADR 40): WAL archived continuously, daily
  base backups, since 2026-11-12 **outside the cluster** (`deploy/pgbackups`, ADR 51: HTTPS with its own CA,
  CNPG's key from OpenBao); the restore drill from there into a new cluster matched the live database (809 files,
  925 versions, 2,894 audit events, a row written after the backup). A restore misses writes whose WAL segment isn't archived yet (~2 min).
- **Kafka** through Strimzi (ADR 35, 41): 4.2.1, one KRaft node; a SCRAM user per service over TLS with
  least-privilege ACLs (`kafka/access.json`); SeaweedFS's filer alone on 9092, write-only to its topic. Compose has
  the same users and ACLs. Their passwords are Strimzi's (generated in the cluster, not in OpenBao: kept so on purpose,
  every client is in the cluster and Strimzi changes broker and Secret together).
- **Credentials** in OpenBao (ADR 42), outside the cluster; ESO makes every Secret from it, Reloader restarts
  their users. Terraform holds none. Every credential rotated on 2026-11-11 after the old state's exposure; rotations
  checked end to end: an Elasticsearch user (12 s), the Postgres owner (CNPG applies it, 32 s), the Redis password
  (102 s), a storage key (the S3 gateway restarts with its service, 74 s); each old value refused.
- **Terraform's state** in a versioned, locked S3 bucket of its own (ADR 43): a concurrent run refused by the lock.
- **Redis** is Valkey 9.1 with a password (ADR 44): no or a wrong password refused.
- **SeaweedFS** through the official chart (ADR 45): master, volume, filer, S3 gateway; no ClusterRole, no API
  token; data copied at the S3 level (1,495 objects, each compared by SHA-256); uploads finalized by the new filer's
  events. The old store's volume deleted after the checks. Every pod non-root with RuntimeDefault seccomp.
- **The audit log in monthly partitions** (ADR 46, migration 013), on the cluster's data: 2,276 rows, the same
  ids (count, max and sum equal before and after), the coming months made, housekeeping as `giodat_app` ran every job.
- **PgBouncer** (ADR 47): CNPG's Pooler (two pods, transaction mode) in front of the primary; every app
  connection on the primary comes from it (3 server connections for the whole app), sessions get the login role's 5 s
  timeout; the APIs' read URL reaches the replica and the primary (`-r`). Compose too: one PgBouncer, 13 service
  processes on 3 server connections, the stack tests pass.
- **Tracing** (ADR 48): Jaeger (in memory, capped) receives from all 10 traced services; a trace_id from an
  API log line opens its trace; a pod can't reach the UI (the NetworkPolicy), only `kubectl port-forward` can.
`e2e.yml` green (2026-11-06, `2079f95`, run by hand): API e2e 30, web 13, admin 5, about 9 minutes, then on a
second runner in host mode on the dev VM (label `vm-host`). Since 2026-11-11 both workflows ask for the isolated
runner VM's labels instead (`e2e-vm`, `ubuntu-latest`; `deploy/ci-runner`, ADR 39), which isn't built yet:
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
  Several Next instances share refreshes through Redis (`REDIS_URL`, ADR 38). Checked 2026-11-11: two web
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
- The kind lab's recovery paths that haven't been run: OpenBao after a host reboot (sealed until `setup.sh`;
  ESO keeps the Secrets it has meanwhile), rolling Terraform's state back to an older version (RUNBOOK), a
  PgBouncer pod or the replica failing under load (the reads through `-r`, `postgres_read` in `/readyz`).
- The `extractor` container (no network, Unix socket): `make e2e` (30/30) and `make web-e2e` pass against the rebuilt
  stack with `--concurrency 1`. Sharing one extractor between scaled extract workers (`--concurrency N`, "busy" →
  retried) is unit-tested only.

## Open items / next steps

### Decisions pending

- **Remove the in-memory repository? (raised 2026-11-22; the user: leave it for now, to consider.)** `MemoryRepo`
  (~690 lines of `adapters/memory.py`) mirrors `PostgresRepo` (invariant 9): 15 of the month's 20 commits touching
  `postgres.py` changed it too, and it already drifts (architecture candidate 1 under Tasks). Common practice: test
  repositories and services against the real database in a container; fakes only for external systems with simple
  behaviour. Options: (1) remove `MemoryRepo`, Postgres-only for repos and services, keeping the other memory
  adapters (store, bus, index, scanner, limiters, billing provider) and `drain()` (recommended); (2) Postgres-only
  for new areas only (ADR 21's suggestion); (3) keep both. Costs of (1): the quick run goes from 43 s (memory only)
  to ~2-2.5 min (today memory + Postgres: 3 min 4 s), mostly won back by a migrated template database cloned per
  test and `pytest-xdist` (a new dev dependency); every run needs Postgres (CI already requires it). Steps if chosen:
  an ADR, the `c` fixture Postgres-only, the `memory_only` tests ported or deleted, `MemoryRepo` deleted, invariant 9
  and CLAUDE.md's twin rules rewritten (a CLAUDE.md diff for the user).

(The cross-database migrate race was decided 2026-11-12: serialised across the cluster, ADR 52.)

The platform decisions were settled on 2026-11-05 (ADR 26). Before going public the user checks the name's
trademarks and registers a domain; whether "asset" replaces "file" is decided with the first DAM spec.

Fact for planning: `tenants.keep_versions` defaults to 20 old versions per file; 0 keeps none (only the current
version); there is no "unlimited" value.

### Tasks

- **Terraform on kind, what's left:** OpenBao's lab shortcuts (one unseal key on disk, the root token in use; production: auto-unseal and the IdP).
- **Production deployment config (target platform undecided: Kubernetes/Helm, ECS, …):** practised on the kind lab
  (`deploy/k8s` + `deploy/terraform`: per-service credentials from a secret manager, operators for the data services,
  the no-network extractor, `migrate` as a Job), not a production deployment. Still needed: manifests per service carrying the
  per-service credentials and env split from compose; the extract sandbox with no network and gVisor (`runsc`) or
  Firecracker; secrets from a secret store (not env files); the README "Production swaps" (JWKS/RS256 auth, S3 with
  bucket notifications instead of SeaweedFS + `adapter/`, CDN download domain, managed Kafka/Postgres/ES/Redis);
  `migrate` as a pre-deploy job; `api-internal` + `operator-web` on an internal network only (invariant 11).
- **After the 2026-11-11 audit, still open:** Renovate is configured (digests pinned, `deploy/k8s` covered) but no bot
  runs it on the local Gitea, so nothing proposes updates yet. The admin consoles' CSP (`form-action 'self'`) hasn't
  been run against SSO (`docker-compose.oidc.yml`): with JavaScript on, the sign-in redirect is a client navigation
  (fine); a no-JS form POST redirecting to the IdP would be blocked. Exact-version images without a digest (TEI,
  Jaeger, Elasticsearch, the exporter) are pinned by version only. Container starts failed with "unable to create session key:
  disk quota exceeded" (the kernel's per-user key quota under rootless Docker, 200 keys, one per container): the user
  raised it to 2,000 on 2026-11-12 (`/etc/sysctl.d/90-rootless-docker-keys.conf`; SETUP.md Part 1.4).
- **Usage metering for billing** (ADR 53; GLOSSARY "Billing"): built 2026-11-12 (steps 1-5 and the review
  follow-up): AI tokens per model and seats rolled up daily, the close (catching up missed months), adjustments, the
  purged-user placeholder, retention, the push (closed rows as the queue; the `file` provider stands in), the API,
  the console pages and the CSV download, the `BillingPushBehind` alert. Verified on compose and on kind (2026-11-12,
  4f6e28e: migrations 016-019 applied, `make e2e` 31, `make web-e2e` 13, `make admin-e2e` 6). Open: the first real
  close runs on 4 December (check kind's frozen November and the `file` provider's report then); until then
  adjustments, the push and the download have no stack test (closing a month on a stack freezes it for good); a real
  billing provider (one adapter behind `BillingProvider`).
- **Kind against compose** (checked 2026-11-12): kind runs every app service and, since 2026-11-12, what compose has:
  Prometheus with compose's 21 rules (ADR 54: targets up, WorkerDown fired on purpose and reached Alertmanager,
  mail through Mailpit, resolved mail too, MalwareUploaded on the EICAR upload), ask through a model service outside
  the cluster (ADR 55: `llm_backend` = ollama, answered in 8 s; Claude's key goes to OpenBao `llm`), `make
  search-eval` (the same numbers as compose: hit@1 55/86/82%, cross-lingual 0/50/50%) and `make load-probe` (held:
  429s, never a timeout or 500) through `make kind-e2e ARGS=...`. SSO and load-ingest since ("Kind closer to production"). Compose-only:
  CI's `e2e.yml`.
- **Disk on the dev VM** (2026-11-18: 58 GB free of 295, 80%): the kind nodes keep every image they replaced (first
  `kind load`'s records, since the registry the old digests: 17-21 GB per node) and Docker 29's builds leave cache and
  dangling images; `make kind-up` cleans all three each run since e383cb7 (32 GB freed). 2026-11-18, later: 11 GB more
  (67 GB free, 77%), nothing that needs a rebuild or a download: host-Docker copies of kind's platform images (the
  nodes pull through the lab's caches), the old `search-dev-*` images, `clamav:stable`, minikube's cache. Then the
  real culprit, 81 GB: the old rootful Docker's images in the system containerd's store (`/var/lib/containerd`;
  Docker 29 keeps images there, not in `/var/lib/docker`), unused since the move to rootless. The user retired it
  (`docker.service`, `docker.socket`, `containerd.service` disabled; `/var/lib/containerd` and `/var/lib/docker`
  removed): rootless Docker and the kind nodes run their own containerd. Now 133 GB used, 148 GB free (48%).
- **Search quality:** `make search-eval` (12 docs EN/DE, 22 queries). Baseline 2026-11-03, hit@1 keyword 55% / vector
  86% / hybrid 82%; cross-lingual 0 / 50 / 50%. Open: hybrid trails vector alone (RRF gives a wrong keyword match
  equal weight), and "Wie viele Urlaubstage habe ich?" misses the English leave policy in every mode. Grow the
  corpus with real documents before tuning fusion weights.
- **Artifacts in their own bucket** (parked behind the no-network sandbox): the extract worker's storage key can write
  all of `uploads-clean`, so a worker compromise could replace a scanned file that others download. With an
  `uploads-artifacts` bucket it would only read clean files. Touches the API's dedupe copy, index, deleter and existing
  artifacts (move, or read both during a transition).
- **Architecture review, 2026-11-19 (deepening candidates, for later):** an `improve-codebase-architecture` pass over
  the last 200 commits' hot spots; none touches a CLAUDE.md ruling. In order of strength:
  1. Done 2026-11-23: the repo ports own which fields an update may touch (`ports.FILE_UPDATABLE`,
     `TENANT_UPDATABLE`, `ACCOUNT_UPDATABLE`); both repos refuse any other field before looking the record up, and
     an update with no fields is False on both (`test_updates_refuse_fields_outside_the_ports_lists_on_both_repos`).
     Was: `MemoryRepo` set whatever it was given, `used_bytes` included (invariants 6, 9).
  2. The deploy tests read the kind overlay in one place (strong): the cheap first step done 2026-11-23. A loader at
     the top of `test_deploy_config.py` parses the overlay once (`OVERLAY`, `PATCHES`), selects as kustomize does
     (`Patch.applies_to`: kind, and the target name as an anchored regex), and derives what kind removes
     (`DELETED_ON_KIND`: a top-level `$patch: delete` only). The old substring test counted the APIs' and web apps'
     Deployments as deleted (their patches delete env entries), so the hardening test skipped all five; it checks
     them now. Left: `kustomize build` as the source (what kind really runs), not in CI: a supply-chain addition,
     ask first.
  3. Done 2026-11-23: `deploy/terraform/kind-lib.sh`, sourced by `kind-e2e`, `kind-load-ingest`, `kind-load-probe`,
     `kind-upgrade-drill`, `kind-oidc-refresh-check` and `kind-rollout-check`: `k`, the port-forwards
     (`kind_forward`, stopped by `kind_stop_forwards`), the waits (`kind_wait`, `kind_api_ready`), the JWT secret
     (`kind_jwt_secret`: none, as from a sealed OpenBao, stops the script), the edge CA, the APIs' LLM budget. Its
     test runs it with a stub `docker` (`test_a_sealed_openbao_stops_a_kind_script_instead_of_an_empty_token`);
     another checks no script reads the secret, the CA or a forward itself (`kind-deploy` and `kind-restore-drill`
     source it too: `k`, `kind_argo`). Two tests still check an order by text position (the probe waits for storage
     before it runs; the drill builds before the traffic): there the order is the behaviour, and a static test can
     only read it from the text; running the scripts is the real proof (the kind runs).
  4. Done 2026-11-23: one table, `Topics.consumers` (each consumer worker and the topic it reads), which the CLI's
     choices, `bootstrap.stage()`, the retrier's targets (`Settings.stage_topics`) and the reconciler's re-sends (with
     `domain.STAGE_INPUT`, the pipeline stages' input statuses) are taken from. `kafka/access.json` stays the Kafka
     setup's own file; `test_each_consumer_worker_is_wired_launched_and_allowed_from_one_table` checks every copy
     against the table, each worker's Kafka login included (it reads its own topic and no other).
  5. Done 2026-11-23: `OCR`, `ES_REFRESH`, `LOG_LEVEL`, `LOG_FORMAT`, `METRICS_PORT` and `MIGRATIONS_DIR` (the
     last env reads outside `config.py`) are `Settings`, in the README's configuration reference (so `test_docs.py`
     checks them); `OCR`, `LOG_FORMAT` and `ES_REFRESH` refuse a misspelt value at start (before: no OCR, plain-text
     logs, or an error at the first write).
- **Code audit, 2026-11-19 (`ponytail-audit`, for later; read, nothing run):**
  1. **Billing:** fixed 2026-11-21 (a new row gets the live snapshot, in both repos). Was: a UTC day with no
     housekeeping run is billed as zero storage. The next day's re-roll of yesterday (`UsageService.rollup`,
     `snapshot=False`) inserts its row with `storage_bytes` at the column default, 0 (`migrations/006`), so
     `storage_gb_months` counts 0 instead of carrying the day before, and the close freezes it. Fix: always insert
     the live snapshot values, overwrite them only when `snapshot=True` (`postgres.py` `rollup_usage`, its memory
     twin); test: a rollup on D+1 with none on D keeps D's storage at `used_bytes`. Rows written with 0 before the
     fix aren't repaired: checked on kind 2026-11-21, none to repair (no row with every snapshot column at its default
     for a tenant that existed; 287 zero rows were days before their tenant existed, which the fix stops writing; no
     billing period closed yet). Changed 2026-11-22 (ADR 62, never overbill): a day no run recorded gets storage 0,
     and billing counts a day without a row as zero instead of carrying the day before; the next day's re-roll and
     the close lower a day's storage to the bytes held at its end (arrived and not yet ended by then: migrations
     020 and 021); the monthly figure rounds down.
  2. Done 2026-11-23 (architecture candidate 1 above): the memory repo now refuses the update fields Postgres refuses.
  3. Done 2026-11-23 (architecture candidate 3): no kind script exports an empty JWT secret any more.
  3b. Found 2026-11-23: `make kind-e2e` right after a deploy can fail in cascade. The model's first ask after it was
     unloaded took 75 s on a loaded machine (6 cores, the model on the CPU), past web-e2e's 45 s; the lab starved,
     probes timed out and a port-forward dropped (ERR_CONNECTION_REFUSED on :3001). A rerun with the model loaded
     passed 13/13. Fix if it recurs: warm the model in `kind-e2e.sh` before the browser suites (one ask, or
     `ollama run` with a keep-alive).
  4. A restore whose copy fails (storage blip, source pruned after the `head`) leaves its new version pending with
     the bytes reserved until `PENDING_TTL_S` (24 h); a second click reserves them again. Fix: end it (`FAILED`) on a
     copy failure and re-raise; test with a failing `store.copy`.
  5. `uploads.py` redefines `DEAD`; import `domain.DEAD`.
- **Housekeeping, reviewed 2026-11-21 (for later; read, nothing run):** its jobs run one after another
  (`Housekeeper.run_once`), on purpose: the usage rollup must finish before the billing close, and every call has a
  time limit, so a slow run only delays cleanup. Left:
  1. `expire_idempotency_keys` is one unbatched UPDATE (`postgres.py`): after a backlog (housekeeping down for days)
     it can pass the 5 s `statement_timeout`, roll back, and fail the same way every hour, for good. Fix: batch it like
     `_purge`; test: a backlog larger than a batch ends cleared.
  2. Pruning takes at most 500 versions a run (`versions_to_prune`), ~12k a day: a big tenant lowering
     `keep_versions` waits days for its quota back. Raise or loop only if that happens.
  3. A job failing every run shows only in the logs (billing alone has an alert): a failed-jobs counter labelled by
     job and an alert on it (with the design review's "housekeeping hasn't completed a run" below).
- **Usage rollup and billed-storage settling at scale (measured 2026-11-23, synthetic data on Postgres 16):** before,
  settling was one sum per usage row over the whole `files` table (no index covered deleted files), and the rollup
  counted each tenant's users without an index: at kind's size (2,100 tenants, 2,200 files) the month close's
  settling took 5.7 s, over the 5 s statement timeout; at 5,000 tenants and 3M versions the rollup took 30 s and
  settling one day 230 s. Now settling is one pass over the versions, the live counts are grouped, `users` has an
  index (migration 022) and both run with a 120 s timeout: at 5,000 tenants and 3M versions, rollup 3.1 s, settling
  one day 4.2 s, a month 7.1 s. Left: both grow with the versions (one full read per run); past ~30M versions, keep a
  per-tenant daily total as versions arrive and end (the `shortcut:` on `_SETTLE_SQL`).
- **The migration runner can't build an index CONCURRENTLY (found 2026-11-23, for later):** a `-- migrate:
  no-transaction` `CREATE INDEX CONCURRENTLY` deadlocks with a second runner waiting for the advisory lock (the build
  waits for the waiter's statement, which waits for the build's lock; `test_concurrent_runs_apply_each_migration_once`
  fails with one), though README offers it for exactly that. Migration 022 builds its small index in a transaction
  instead. Fix when a large table needs one: wait for the lock with `pg_try_advisory_lock` in a loop (no statement
  left waiting), and keep the concurrent-runs test with such a migration in it.
- **Audit events outside the change's transaction (found 2026-11-22, for later; read, not verified):**
  `AuditService.record` writes the event after the change it records, in its own transaction. Data-returning reads
  fail closed (invariant 10), but an admin or sharing action whose audit write fails stays committed with no event
  (counted in `AUDIT_ERRORS`, logged). First: list which actions that covers. If they must be all-or-nothing, the
  fix is the repo method taking the audit event into its own transaction (as `transition` takes `outbox`), not a
  unit of work (ADR 21: one transition, one transaction).
- **Audit retention against common practice (reviewed 2026-11-22; read, not verified).** The pruning itself is the
  usual approach: ~13 months (`AUDIT_RETENTION_S`), monthly partitions dropped whole (ADR 46), append-only (trigger
  plus no `UPDATE` grant), batched purge in housekeeping.
  1. **Soon (security classes 16, 17):** the app role has plain `DELETE` on `audit_events`
     (`migrations/013_audit_partitions.sql:135`), so a compromised API or worker could delete any audit row,
     today's included. Fix: revoke `DELETE` from `giodat_app`; purge only through a `SECURITY DEFINER` function that
     refuses rows younger than the retention (as the partition drop already does). First reproduce: delete a fresh
     audit row as `giodat_app`.

  Before outside customers, or when a contract asks:
  2. Archive a month to write-once storage (an S3 bucket with Object Lock, a cold storage class) before dropping it,
     kept longer than the hot table (e.g. PCI DSS: 12 months, 3 readily available).
  3. Legal hold: pause deletion for one tenant during an investigation or a lawsuit (also under "Ideas").
  4. Retention per tenant (contracts fix their own).
  5. Audit log export or streaming to the customer's tools (S3, Splunk, Datadog); today only `GET /v1/audit`.

  Unchecked: how a user purge treats their audit rows under GDPR erasure (`actor_id` kept or pseudonymised, as
  billing seats are).
- **Design review, 2026-11-19** (`docs/DESIGN_REVIEW_2026-11-19.md`, for later), in its suggested order:
  1. Now: the background jobs (reviewed item 5): the code audit's billing fix above (done 2026-11-21), and an alert
     when housekeeping hasn't completed a run for a few hours (not only its pod down).
  2. Before outside customers: a tenant-isolation test over every tenant-scoped repository method (item 1; row-level
     security later if wanted), and decide production's target so compose and kind stop being two copies (item 4).
  3. Before connectors or bulk import: pipeline fairness (item 2): more partitions, then a per-tenant in-flight cap
     at the relay or a bulk lane.
  4. When load is planned: measure Postgres's ceiling on the read path (item 3; batched audit writes only if needed);
     search quality alongside, once real documents exist (item 6).
  Smaller (item 7): encryption at rest and per-tenant keys, tenant export, the memory twins' guard.
- **The isolated CI runner** (`deploy/ci-runner`, ADR 39): written, not built or tested (the user's
  decision): build the VM, make Gitea reachable from its network, run `runner-loop.sh`, then retire the dev VM's two
  runners (the README says how). If `ci.yml`'s GitHub action clones keep breaking: mirror the actions in Gitea
  (`DEFAULT_ACTIONS_URL = self`).

### Deferred until load shows a need

From the design review 2026-11-02 (`docs/DESIGN_REVIEW_2026-11.md`): items 1-8 are done (4: the audit log in monthly
partitions, ADR 46; 6: PgBouncer and replica reads, 47; 7: ADR 36-38), and 9's distributed tracing
(OpenTelemetry to Jaeger, 48). Left from 9:

- Sharing needs the recipient's prior sign-in (SCIM or invitations, see the product ideas); a share change rewrites all of a
  file's chunks (store ACLs per file or batch, if share changes become frequent); search fetches 250 chunks per
  query to keep pages consistent (measure the latency on the real cluster).
- A dedicated index (behind a per-tenant alias) for the few largest tenants, everyone else on the shared routed
  index (`ES_ROUTE_BY_TENANT`). Trigger: one tenant holds over ~10–20% of the chunks, or one shard is much
  larger/busier than the rest (`_cat/shards`, per-shard search latency). Not per-tenant aliases for everyone
  (cluster metadata grows with tenants).

### Ideas, and decided against

- Not built yet: in-browser PDF preview; connectors (Drive/SharePoint/Slack), share links, groups/teams, SCIM,
  retention/legal hold, PII detection, webhooks/API keys, reranker.
- Decided against for now: upload notifications over SSE. Polling is per tab, only while uploads process,
  batched (≤100 ids) and backs off 1.5→10 s; SSE would need Postgres NOTIFY, an async streaming API endpoint,
  a Next relay and a fallback. Revisit only if real polling load shows up.

## Security audits

- 2026-11-20, secret scan of the whole history before a public mirror (gitleaks v8.28.0, all 317 commits at
  `fe404e5`): no secret. Five false positives (a Secret's key name, a test-only JWT secret, a function signature),
  each read and listed with its reason in `.gitleaksignore`; with it, gitleaks finds nothing. Also grepped by hand:
  no private keys, API tokens, personal email or home paths in any commit (authors `bach <bach>`). Not scanned:
  files never committed. Before publishing (not done): no LICENSE yet; never a self-hosted runner on a public repo.
- 2026-11-19, full audit (all 17 classes, the design pass, the whole repo at `6d24748`, 81 commits since the last; the
  kind lab checked live: pods' Secrets and service-account tokens, NetworkPolicies, the storage keys' origin, the
  backups store). No high or medium findings; three low, **all open, to fix later** (the user's call):
  1 (low, anyone, class 17): requests refused at the edge are invisible: nothing scrapes Traefik (no ServiceMonitor
  or PodMonitor), so a flood the edge stops (429 per address, 503 in-flight, since `4fc1f4a`) raises no alert;
  `IpGuardCutOff` sees only the API's guard. Fix: the Traefik chart's Prometheus metrics + ServiceMonitor, an
  `EdgeRefusingRequests` alert with a rule test. 2 (low, retention, class 9): old Postgres backup generations never
  expire: CNPG's 7-day retention prunes only the current serverName; generation 1 (`giodat-pg`, 109 MB) is still in
  `pg-backups`, so the terraform README's "restorable for the retention (7 days)" is false for older generations.
  Fix: a RUNBOOK step (delete an old generation's prefix once the new one has a base backup older than the
  retention), correct the README; deleting generation 1 needs the user's OK. 3 (low, a compromised upstream, class
  14): `openbao/openbao:2.7.2` and `ghcr.io/cloudnative-pg/pgbouncer:1.25.1` (in a Terraform string, unseen by
  Renovate) pinned by version only, not on the version-only list (TEI, Jaeger, ES, the exporter). Fix: digests, and a
  Renovate regex manager or a place it looks. Noted, not a finding: the operator console's CSV export is a GET that
  writes an audit row (a cross-site link can trigger a download + an audit entry, not read it; internal console).
  Clean: classes 1-8, 10-13, 15, 16 (checked, nothing found). Dependencies: pip-audit runtime and adapter none; `npm
  audit --omit=dev` 0.

- 2026-11-11, full audit (all 17 classes after the OWASP Top 10:2025 additions, the design pass, the whole repo at
  `3165a79`, the stacks probed); fixed 2026-11-12. Seven findings, all fixed:
  1 (medium, a compromised stage worker: other tenants' data destroyed): the deleter acted on a message's content;
  every worker may write the retry topics, which the retrier republishes anywhere. Reproduced in memory and on
  compose; now it checks Postgres (dead version, deleted file, a recorded purge: migration 015) and takes keys from
  the record (`02c0f5f`, `87ea577`; ADR 49). 2 (medium, anyone who can reach the dev machine): compose published
  every port on all interfaces, SeaweedFS's unauthenticated filer and master included (`aa9ebd9`). 3 (low): root
  containers: files-proxy, the adapter, embeddings, the Jobs; ClamAV's init now keeps 5 capabilities (`9fb9aeb`).
  4 (low): floating image tags and CI actions by tag (`1ed0e41`, `533108f`). 5 (low): the admin consoles sent no CSP
  (`bc16092`). 6 (low): no security alerts; malware wasn't counted (`a620797`). 7 (low): the OIDC store didn't pin
  the GCM tag length, not exploitable; kind's plain links stated (`fc964b0`, ADR 50). Clean: classes 1, 3-8,
  10-12 (checked, nothing found). Found on the way: `make web-test` had failed since `fcbf944` (eslint globals) and
  PgBouncer kept a recreated Postgres's old address (`9691822`). Verified on compose and kind: make e2e 31, web 13,
  admin 5. Dependencies: Python and the adapter none; npm the same two `postcss` advisories via Next 15.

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
- Dependency scan (2026-11-11, `uv.lock`: OpenTelemetry SDK 1.45.2, the OTLP/HTTP exporter, the psycopg, requests and
  botocore instrumentations 0.66b2, protobuf 7.36.2): pip-audit, runtime: none.
- Dependency scan (2026-11-19, `package-lock.json`: Next 16.4.6, `@next/eslint-plugin-next` 16.4.6): `npm audit
  --omit=dev`: 0 vulnerabilities (the `postcss` advisories via Next 15 are gone: PostCSS 8.5.23). Python locks unchanged.
- Dependency scan (2026-11-11, `@redis/client` 6.3.1 added to `packages/shared`): `npm audit --omit=dev`: nothing new,
  the same two (`postcss` high via `next` 15, `next` moderate through it), left open as above. Python locks unchanged.
