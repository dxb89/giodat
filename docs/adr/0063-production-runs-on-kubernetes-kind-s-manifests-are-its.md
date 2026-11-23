# 63. Production runs on Kubernetes; kind's manifests are its base

- Date: 2026-11-23
- Status: Accepted; not built yet (no production deployment exists)

The user's decision (design review 2026-11-19, item 4). Every infrastructure change landed twice, in compose and in
kind's overlay, with static tests for both (`test_deploy_config.py` changed in 72 of 200 commits), and production's
target was undecided, so a third copy was coming. Kind already is the dev stack (ADR 56) and runs what production
needs: operators for the data services, GitOps (ADR 58), per-service credentials from a secret manager (ADR 42),
NetworkPolicies, Pod Security `restricted`, backups proven by a restore.

Decided: production is Kubernetes. `deploy/k8s` (base and the kind overlay) is what production's own overlay builds
on; nothing new is written for compose that kind already covers. Compose stays for what kind can't do today, CI's
`e2e.yml` on the runner VM and the dev features that need no cluster (the OIDC mock, `load-ingest` on a laptop), and
shrinks or goes once CI runs against a cluster.

Common practice: one set of manifests (Kustomize overlays or a Helm chart) promoted from a dev cluster to production,
a managed Kubernetes service in production. Left open: which provider, and whether production's overlay swaps the
lab's operators for managed services (Postgres, Kafka, Elasticsearch, Redis: README "Production swaps").

Consequences: an infrastructure change is made for kind first and checked there; compose follows only where it still
runs the thing. When CI can run against a cluster, compose's `e2e.yml` moves there and compose's deploy tests go with
it.
