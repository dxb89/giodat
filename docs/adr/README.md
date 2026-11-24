# Architecture decision records

Decisions made while designing and building Giodat (named searchsvc until 2026-11-05; older records keep that
name), one file each, in order, with the reasoning. Read them before changing architecture. Until 2026-11-20 they
were one file, `docs/DESIGN_LOG.md`; the numbers are unchanged, so "DESIGN_LOG 27" (in the applied migrations,
which can't change) is ADR 27, and a bare number inside a record ("see 19", "changes 23") is another record.

Records are history: add, don't edit. When a decision changes, write a new record that names the old one and
says what changed and why, and update the old one's **Status** line to point to it. The only other edits to an
old record are corrections of facts it got wrong. A new record: the next number, `NNNN-short-title.md`, the
same header (title, Date, Status), and a line in the table below (`tests/unit/test_docs.py` checks the table
against the records). Date is the day a record was first committed: 1-13 came with the repository's first commit,
not on the days they were decided.

| # | Decision | Date | Status |
|---|---|---|---|
| 1 | [Core search architecture](0001-core-search-architecture.md) | 2026-11-01 | Accepted; the hashing embedder replaced by 19 |
| 2 | [Upload path](0002-upload-path.md) | 2026-11-01 | Accepted |
| 3 | [Pipeline](0003-pipeline.md) | 2026-11-01 | Accepted; extraction's isolation replaced by 17 and 28 |
| 4 | [API & runtime](0004-api-runtime.md) | 2026-11-01 | Accepted |
| 5 | [Identity, tenancy, security](0005-identity-tenancy-security.md) | 2026-11-01 | Accepted; dev header auth later also needs `ALLOW_INSECURE_DEV_HEADERS` |
| 6 | [Collaboration features](0006-collaboration-features.md) | 2026-11-01 | Accepted; facet counting changed by 12 (recounted against Postgres) |
| 7 | [Observability](0007-observability.md) | 2026-11-01 | Accepted; `/metrics` moved to its own port by 12 |
| 8 | [Admin console](0008-admin-console.md) | 2026-11-01 | Accepted |
| 9 | [End-user web app](0009-end-user-web-app.md) | 2026-11-01 | Accepted |
| 10 | [Upload robustness fixes (from a code review)](0010-upload-robustness-fixes-from-a-code-review.md) | 2026-11-01 | Accepted; refreshes shared across instances by 38 (Redis); "middleware" is `proxy.ts` since Next 16 |
| 11 | [Delayed retry topics instead of in-process backoff](0011-delayed-retry-topics-instead-of-in-process-backoff.md) | 2026-11-01 | Accepted |
| 12 | [Ops hardening (readiness, facets, fan-out, metrics/docs, per-IP limits)](0012-ops-hardening-readiness-facets-fan-out-metrics-docs-per-ip.md) | 2026-11-01 | Accepted |
| 13 | [Test parity, migrations, locks, multipart cleanup](0013-test-parity-migrations-locks-multipart-cleanup.md) | 2026-11-01 | Accepted; its two-repository test suite replaced by ADR 65 (Postgres only) |
| 14 | [Search pages and tenant routing](0014-search-pages-and-tenant-routing.md) | 2026-11-02 | Accepted |
| 15 | [OCR inside the extraction sandbox](0015-ocr-inside-the-extraction-sandbox.md) | 2026-11-03 | Accepted; its open items done by 16 and 17 |
| 16 | [Credentials per service](0016-credentials-per-service.md) | 2026-11-03 | Accepted; the role renamed by 27, the old one dropped by 29 |
| 17 | [Extraction in a container with no network](0017-extraction-in-a-container-with-no-network.md) | 2026-11-03 | Accepted; the Kubernetes sidecar plan replaced by 28 |
| 18 | [Rebuilding the search index (`reindex`)](0018-rebuilding-the-search-index-reindex.md) | 2026-11-03 | Accepted |
| 19 | [A real embedding model, as a service](0019-a-real-embedding-model-as-a-service.md) | 2026-11-03 | Accepted |
| 20 | [The reconciler tells a backlog from a lost message](0020-the-reconciler-tells-a-backlog-from-a-lost-message.md) | 2026-11-03 | Accepted; outages no longer count, by 23 |
| 21 | [Direction: a content platform (DAM, generation, orchestration)](0021-direction-a-content-platform-dam-generation-orchestration.md) | 2026-11-03 | Direction, not built; its open questions settled by 26 and 27 |
| 22 | [One module ends a version](0022-one-module-ends-a-version.md) | 2026-11-04 | Accepted |
| 23 | [An outage never fails a file](0023-an-outage-never-fails-a-file.md) | 2026-11-05 | Accepted; the flag's freshness changed by 24 |
| 24 | [The outage flag's freshness follows STUCK_AFTER_S](0024-the-outage-flag-s-freshness-follows-stuck-after-s.md) | 2026-11-05 | Accepted; changes 23 |
| 25 | [Two gaps found reviewing the outage work](0025-two-gaps-found-reviewing-the-outage-work.md) | 2026-11-05 | Accepted |
| 26 | [Platform decisions](0026-platform-decisions.md) | 2026-11-05 | Accepted; settles 21; the stateful names' timing changed by 27 |
| 27 | [The stateful names renamed now, not when public](0027-the-stateful-names-renamed-now-not-when-public.md) | 2026-11-05 | Accepted; changes 26 |
| 28 | [On Kubernetes the extractor is its own pod, not a sidecar](0028-on-kubernetes-the-extractor-is-its-own-pod-not-a-sidecar.md) | 2026-11-06 | Accepted |
| 29 | [The old role dropped without ever failing a migration](0029-the-old-role-dropped-without-ever-failing-a-migration.md) | 2026-11-06 | Accepted; its known limit settled by 52 |
| 30 | [A local model for ask, isolated like the extractor](0030-a-local-model-for-ask-isolated-like-the-extractor.md) | 2026-11-07 | Accepted; a busy or failing model degrades instead of 503 since 31 |
| 31 | [A busy or failing model degrades ask to quoting the passages](0031-a-busy-or-failing-model-degrades-ask-to-quoting-the-passages.md) | 2026-11-07 | Accepted |
| 32 | [Terraform owns the platform, Kustomize the app](0032-terraform-owns-the-platform-kustomize-the-app.md) | 2026-11-11 | Accepted; deploying the app replaced by 58 (Argo CD), credentials moved by 42; its "not yet" done by 33-35 and 43 |
| 33 | [Elasticsearch through ECK, security on, one user per job](0033-elasticsearch-through-eck-security-on-one-user-per-job.md) | 2026-11-11 | Accepted |
| 34 | [Postgres through CloudNativePG on the kind lab](0034-postgres-through-cloudnativepg-on-the-kind-lab.md) | 2026-11-11 | Accepted; backups done by 40 and 51 |
| 35 | [Kafka through Strimzi on the kind lab](0035-kafka-through-strimzi-on-the-kind-lab.md) | 2026-11-11 | Accepted; users, TLS and topics done by 41; three brokers tried and reverted by 60 |
| 36 | [Identity changes reach every API process at once](0036-identity-changes-reach-every-api-process-at-once.md) | 2026-11-11 | Accepted |
| 37 | [Purging a user is a job for the deleter](0037-purging-a-user-is-a-job-for-the-deleter.md) | 2026-11-11 | Accepted |
| 38 | [The web apps' token refreshes shared through Redis](0038-the-web-apps-token-refreshes-shared-through-redis.md) | 2026-11-11 | Accepted |
| 39 | [CI jobs run on a disposable VM, never a developer's machine](0039-ci-jobs-run-on-a-disposable-vm-never-a-developer-s-machine.md) | 2026-11-11 | Accepted |
| 40 | [Postgres backups on the kind lab, proven by a restore](0040-postgres-backups-on-the-kind-lab-proven-by-a-restore.md) | 2026-11-11 | Accepted; the backups moved outside the cluster by 51 |
| 41 | [Kafka: a login per service, least-privilege ACLs, SeaweedFS's narrow exception](0041-kafka-a-login-per-service-least-privilege-acls-seaweedfs-s.md) | 2026-11-11 | Accepted |
| 42 | [Credentials in a secret manager: OpenBao, the External Secrets Operator, Reloader](0042-credentials-in-a-secret-manager-openbao-the-external.md) | 2026-11-11 | Accepted |
| 43 | [Terraform's state in an S3 bucket of its own](0043-terraform-s-state-in-an-s3-bucket-of-its-own.md) | 2026-11-11 | Accepted |
| 44 | [Redis on kind: Valkey through its chart, with a password](0044-redis-on-kind-valkey-through-its-chart-with-a-password.md) | 2026-11-11 | Accepted |
| 45 | [SeaweedFS on kind: the official chart, one of each](0045-seaweedfs-on-kind-the-official-chart-one-of-each.md) | 2026-11-11 | Accepted |
| 46 | [The audit log in monthly partitions](0046-the-audit-log-in-monthly-partitions.md) | 2026-11-11 | Accepted |
| 47 | [PgBouncer and a read replica](0047-pgbouncer-and-a-read-replica.md) | 2026-11-11 | Accepted |
| 48 | [Distributed tracing with OpenTelemetry](0048-distributed-tracing-with-opentelemetry.md) | 2026-11-11 | Accepted |
| 49 | [The deleter acts on what Postgres says, not on what a message says](0049-the-deleter-acts-on-what-postgres-says-not-on-what-a.md) | 2026-11-12 | Accepted |
| 50 | [Which links on the kind lab are encrypted, and which are not](0050-which-links-on-the-kind-lab-are-encrypted-and-which-are-not.md) | 2026-11-12 | Accepted |
| 51 | [Postgres backups outside the cluster](0051-postgres-backups-outside-the-cluster.md) | 2026-11-12 | Accepted |
| 52 | [Migrations serialised across the cluster](0052-migrations-serialised-across-the-cluster.md) | 2026-11-12 | Accepted |
| 53 | [Usage metering for billing: the plan](0053-usage-metering-for-billing-the-plan.md) | 2026-11-12 | Accepted; built 2026-11-12 (STATUS); billed storage (missed days, bytes held at a day's end, rounding) amended by ADR 62 |
| 54 | [Monitoring on kind: kube-prometheus-stack, compose's rules](0054-monitoring-on-kind-kube-prometheus-stack-compose-s-rules.md) | 2026-11-12 | Accepted |
| 55 | [Ask on kind: an outside model service, like Claude's API](0055-ask-on-kind-an-outside-model-service-like-claude-s-api.md) | 2026-11-12 | Accepted |
| 56 | [Kind is the dev stack, compose the second](0056-kind-is-the-dev-stack-compose-the-second.md) | 2026-11-12 | Accepted; `kind-up` deploys through Argo CD since 58; kind has SSO since 57 |
| 57 | [SSO on kind: the identity provider outside the cluster](0057-sso-on-kind-the-identity-provider-outside-the-cluster.md) | 2026-11-12 | Accepted |
| 58 | [GitOps on kind: Argo CD deploys the `lab` branch](0058-gitops-on-kind-argo-cd-deploys-the-lab-branch.md) | 2026-11-18 | Accepted |
| 59 | [An upgrade drill on kind: back to the previous release, then forward, under traffic](0059-an-upgrade-drill-on-kind-back-to-the-previous-release-then.md) | 2026-11-18 | Accepted; writes and short lock waits added by 69 |
| 60 | [Kafka and Elasticsearch on three nodes each: tried, measured, reverted](0060-kafka-and-elasticsearch-on-three-nodes-each-tried-measured.md) | 2026-11-18 | Reverted: kept as the record of the trial |
| 61 | [The edge limits each address before the API does; no external load balancer on kind](0061-the-edge-limits-each-address-before-the-api-does-no.md) | 2026-11-18 | Accepted |
| 62 | [Billed storage is never estimated upward](0062-billed-storage-never-estimated-upward.md) | 2026-11-22 | Accepted |
| 63 | [Production runs on Kubernetes; kind's manifests are its base](0063-production-runs-on-kubernetes-kind-s-manifests-are-its.md) | 2026-11-23 | Accepted; not built yet (no production deployment exists) |
| 64 | [The audit log keeps a year, whatever the app asks](0064-the-audit-log-keeps-a-year-whatever-the-app-asks.md) | 2026-11-23 | Accepted; built by migrations 023-025 (025: the month tables, which 024 missed) |
| 65 | [Repositories are tested against Postgres only](0065-repositories-are-tested-against-postgres-only.md) | 2026-11-23 | Accepted; replaces invariant 9's twin rule (the memory repository mirroring Postgres) |
| 66 | [The deploy tests check the rendered kind overlay](0066-the-deploy-tests-check-the-rendered-kind-overlay.md) | 2026-11-23 | Accepted |
| 67 | [The schema owner is not a superuser](0067-the-schema-owner-is-not-a-superuser.md) | 2026-11-24 | Accepted |
| 68 | [Sharing, admin and billing changes commit with their audit event](0068-sharing-and-admin-changes-commit-with-their-audit-event.md) | 2026-11-24 | Accepted |
| 69 | [Migrations wait seconds for a busy table, and the upgrade drill writes](0069-migrations-wait-seconds-for-a-table-and-the-drill-writes.md) | 2026-11-24 | Accepted |
| 70 | [Artifacts move to their own bucket, in three releases](0070-artifacts-move-to-their-own-bucket.md) | 2026-11-24 | Accepted; steps 1 and 2 done, step 3 to come; steps 2 and 3 amended by 71 |
| 71 | [The artifact move: extract keeps its write until the last step; the move has its own identity](0071-the-artifact-move-keeps-extracts-write-until-the-last-step.md) | 2026-11-25 | Accepted |
