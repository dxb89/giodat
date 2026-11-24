# Kubernetes manifests

The app's one description for Kubernetes (ADR 63): `base/` is every workload, and each environment is an overlay
on it. Today there is one overlay, `overlays/kind`, the dev stack (ADR 56), which Argo CD deploys from Gitea's `lab`
branch (`deploy/terraform/README.md`; a new machine: `deploy/terraform/SETUP.md`). Production's overlay doesn't
exist yet (STATUS, "Production deployment config"): it builds on this same base.

```bash
kubectl kustomize --load-restrictor LoadRestrictionsNone deploy/k8s/overlays/kind   # what Argo CD applies on kind
```

The flag is needed because the base pulls the repo's own config files in through generators (`seaweedfs/s3.json`,
`es/chunks-index.json`, the bucket rules, `files-proxy/nginx.conf`). `tests/unit/test_deploy_config.py` renders the
kind overlay with Argo CD's own kustomize version and checks it (ADR 66).

## The base

Every file is commented; the rules of CLAUDE.md hold here as in compose (credentials per service, invariant 7b; the
no-egress extractor, ADR 28; the internal API never internet-facing, invariant 11).

| File | What |
|---|---|
| `namespace.yaml`, `serviceaccounts.yaml` | the `giodat` namespace; one service account per app, none mounting an API token |
| `config.yaml` | settings every app pod reads (never one only the APIs may hold: workers refuse `LLM_BACKEND=anthropic` without its key) |
| `secrets.yaml` | one Secret per credential and job, with **compose's dev values**: an overlay replaces every one (kind: ESO from OpenBao) |
| `postgres.yaml`, `infra.yaml` | Postgres, Kafka, Elasticsearch, SeaweedFS, Redis, ClamAV and the embedder as compose runs them, single node: placeholders an overlay swaps for operators or managed services (kind: CNPG, Strimzi, ECK, Valkey, SeaweedFS's chart) |
| `migrate-job.yaml`, `init-jobs.yaml` | `db-roles` then `migrate` before the rollout; buckets, Elasticsearch's index and users (Argo CD hooks on kind) |
| `api.yaml`, `workers.yaml`, `web.yaml`, `extractor.yaml`, `tools.yaml` | the APIs (public and internal), the pipeline workers, the web apps and the download proxy, the sandboxed extractor (its own pod, ingress only from extract workers, no egress), the on-demand CronJobs (`dlq-replay`, `orphan-sweep`) |
| `disruption-budgets.yaml` | no voluntary disruption (a node drain, an upgrade) takes both copies of the two-replica apps at once |
| `ingress.yaml` | the public hosts (API, user app, tenant console); the operator console and the internal API get none |

## The kind overlay

Deletes what Terraform provides there (the namespace, every Secret, the data services), points the base's Service
names at the operators' Services, pins the images to the lab registry, and adds default-deny NetworkPolicies with an
allow per caller (`networkpolicies.yaml`), what Prometheus scrapes (`monitoring.yaml`) and the edge's rate limits
(`edge-middlewares.yaml`). Its header comment lists each swap.

## What a production overlay must do

From the kind overlay's swaps and README "Production swaps"; none of it is verified on a production cluster yet:
- **Every Secret from a secret store** (External Secrets, as on kind), never the base's dev values; storage keys,
  Kafka users and Elasticsearch users per service.
- **Managed or operator-run data services** instead of the base's single-node placeholders, with backups for Postgres
  *and* the object storage (STATUS).
- **The extractor under gVisor (`runsc`) or Firecracker**, its NetworkPolicy kept (no egress), and RBAC or admission
  that limits who may create pods carrying its `role: extract-worker` label.
- **`api-internal` and `operator-web` on an internal network only** (invariant 11), with the staff IdP.
- **The web apps built for their real https origins** (`NEXT_PUBLIC_*` and the CSP origins are build-time,
  invariant 14) and an edge that replaces `X-Forwarded-For` (README "Rate limits").
- **Alerts routed to a pager** for `severity: page`, and the Watchdog to a dead man's switch (STATUS).

## Checking that NetworkPolicies are enforced

A cluster without an enforcing CNI accepts NetworkPolicies and ignores them, and the extractor's isolation depends on
them. On a new cluster:

```bash
kubectl apply -f deploy/k8s/checks/networkpolicy-check.yaml
kubectl -n np-check wait --for=condition=Ready pod/web pod/client
kubectl -n np-check exec client -- wget -q -T 5 -O - http://web:8080/   # "hello"
kubectl apply -f deploy/k8s/checks/networkpolicy-deny.yaml
kubectl -n np-check exec client -- wget -q -T 5 -O - http://web:8080/   # fails: no egress, not even DNS
kubectl delete namespace np-check
```

## Lessons kept from the first cluster

The manifests were first run on minikube (2026-11-06, since deleted; its steps are in git history). What it taught,
still true of the base:
- **No start order:** everything starts at once, and the Jobs retry with back-off until their dependencies answer.
- **`runAsNonRoot` needs a numeric user:** `USER app` can't be verified by Kubernetes; the pods set `runAsUser: 1000`.
- **Liveness vs readiness:** `/healthz` never touches a dependency, so a database outage doesn't restart the API;
  `/readyz` only takes a pod out of its Service.
- **A headless Service publishes only ready pods:** Kafka dials its own controller to become ready, hence
  `publishNotReadyAddresses: true`.
- **Limits are real:** the embedder was OOM-killed at 2 GiB while loading its model (it has 3 GiB).
- **Elasticsearch watches the disk:** past its watermark it places no shards (`_cluster/allocation/explain` says so).
- **Secrets are base64, not encrypted:** whoever reads the Secret reads the value; restrict who may.
