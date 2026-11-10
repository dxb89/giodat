# Terraform on kind: the local production imitation

**Practice, not production.** A 3-node kind cluster, with Terraform owning the platform and the app applied from
our Kustomize manifests (`docs/DESIGN_LOG.md` 32). Compose stays the dev stack and what CI tests; `deploy/k8s`
(minikube) explains the manifests themselves. No `sudo` anywhere; run one stack at a time (`docker compose stop`).

| Layer | Owned by | Where |
|---|---|---|
| The cluster | the kind CLI (production: an infra layer, EKS etc.) | `kind.yaml` |
| Namespace, credentials, ingress controller (Traefik) | Terraform | `main.tf`, `variables.tf` |
| The app (every Deployment, StatefulSet, Job, the Ingress, the extractor's NetworkPolicy) | Kustomize, applied by Terraform | `deploy/k8s/base` via `deploy/k8s/overlays/kind` |

## Up (verified 2026-11-11)

```bash
# 1. the cluster (context kind-lab); kind's own network plugin enforces NetworkPolicies (checked with
#    deploy/k8s/checks: with the deny policy a pod reached nothing, not by name, IP or the internet)
kind create cluster --config deploy/terraform/kind.yaml

# 2. the images, from your local Docker (nothing pulled by the nodes; this network breaks big downloads)
docker build -t giodat:dev . && docker tag giodat-dev-web:latest giodat-web:dev \
  && docker tag giodat-dev-admin-web:latest giodat-admin-web:dev && docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
kind load docker-image --name lab giodat:dev giodat-web:dev giodat-admin-web:dev giodat-adapter:dev
# multi-platform public images (postgres, kafka, elasticsearch, ...) fail with "content digest ... not found":
# save this machine's platform only, then load the archive
docker save --platform linux/amd64 -o img.tar postgres:16 && kind load image-archive --name lab img.tar
# (the full list: grep -h "image:" deploy/k8s/base/*.yaml | sort -u)

# 3. the credentials: TF_VAR_* in your shell, never in a file in git. One way: a file outside the repo, mode 600,
#    with random values (TF_VAR_postgres_password, TF_VAR_app_db_password, TF_VAR_jwt_secret,
#    TF_VAR_web_auth_secrets='{"web":"...","admin_web":"...","operator_web":"..."}')
set -a; . ~/.config/giodat/lab.env; set +a

# 4. the namespace first, then seed the embedder's model and ClamAV's signatures into their claims (their
#    downloads break here; deploy/k8s/README.md shows the seed pod), then everything
cd deploy/terraform && terraform init
terraform apply -target=kubernetes_namespace_v1.giodat
terraform apply                     # 67 objects; ~3 min until every pod runs (a saved plan file holds the secrets too)
```

**Check it:** `curl -H "Host: api.giodat.test" http://127.0.0.1:8088/readyz` ("ok", every dependency); the
operator console and `api-internal` are not routed (404: invariant 11). The stack tests use compose's ports, so
forward them as in `deploy/k8s/README.md` and pass the JWT key: `E2E_JWT_SECRET=$TF_VAR_jwt_secret make e2e`, then
`make web-e2e` and `make admin-e2e`. Verified 2026-11-11: 30, 13 and 5 passed; a second `terraform plan`: "No
changes".

## Down

```bash
cd deploy/terraform && terraform destroy     # the platform and the app; the seeded claims stay with the cluster
kind delete cluster --name lab               # everything, including the data
```

## What it taught

- **The chart's schema is checked:** Traefik's chart refused `service.type` (it's `service.spec.type` now), so
  the release failed while everything else applied; the next apply created only the release. Terraform keeps going
  where it can and records what it made.
- **Multi-platform images** don't load with `kind load docker-image` from a Docker that holds one platform; an
  archive of `linux/amd64` does.
- **Secrets in Terraform:** `sensitive` hides them in plans, not in the state: `terraform.tfstate` holds them in
  plain text (git-ignored). Production keeps state in an encrypted remote backend.
- **Who owns what:** the overlay deletes the base's namespace and credential Secrets, so each object has one owner;
  a Secret in both would flip between two values on every apply.

## Next practice steps

The shared services through operators, one at a time: Elasticsearch through ECK, then Postgres (CloudNativePG),
Kafka (Strimzi). Then remote state (a local S3 bucket), and Argo CD for the app. The storage keys are still the
committed dev identities (`seaweedfs/s3.json`).
