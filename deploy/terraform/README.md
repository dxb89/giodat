# Terraform on kind: the local production imitation

**Practice, not production.** A 3-node kind cluster, with Terraform owning the platform and the app applied from
our Kustomize manifests (`docs/DESIGN_LOG.md` 32). Compose stays the dev stack and what CI tests; `deploy/k8s`
explains the manifests themselves (written for minikube, the cluster before this one). No `sudo` anywhere; run one stack at a time (`docker compose stop`).

| Layer | Owned by | Where |
|---|---|---|
| The cluster | the kind CLI (production: an infra layer, EKS etc.) | `kind.yaml` |
| Namespace, every credential (database, tokens, sessions, storage keys), ingress controller (Traefik) | Terraform | `main.tf`, `variables.tf` |
| The app (every Deployment, StatefulSet, Job, the Ingress, the extractor's NetworkPolicy) | Kustomize, applied by Terraform | `deploy/k8s/base` via `deploy/k8s/overlays/kind` |

## Up (verified 2026-11-11)

```bash
# 1. the cluster (context kind-lab); kind's own network plugin enforces NetworkPolicies (checked with
#    deploy/k8s/checks: with the deny policy a pod reached nothing, not by name, IP or the internet)
kind create cluster --config deploy/terraform/kind.yaml

# 2. the images, from your local Docker (nothing pulled by the nodes; this network breaks big downloads).
#    The web and adapter images are compose's builds: `make up` once first (then `docker compose stop`).
docker build -t giodat:dev . && docker tag giodat-dev-web:latest giodat-web:dev \
  && docker tag giodat-dev-admin-web:latest giodat-admin-web:dev && docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
# one platform per archive: `kind load docker-image` fails on multi-platform images ("content digest ... not found")
for i in $(grep -h "image:" deploy/k8s/base/*.yaml | awk '{print $NF}' | sort -u); do
  docker save --platform linux/amd64 -o /tmp/img.tar "$i" && kind load image-archive --name lab /tmp/img.tar; done

# 3. the credentials: TF_VAR_* in your shell, never in a file in git. One way: a file outside the repo, mode 600,
#    with random values (TF_VAR_postgres_password, TF_VAR_app_db_password, TF_VAR_jwt_secret,
#    TF_VAR_web_auth_secrets='{"web":"...","admin_web":"...","operator_web":"..."}',
#    TF_VAR_storage_secret_keys='{"setup":"...","api":"...",...}': one per identity in seaweedfs/s3.json)
set -a; . ~/.config/giodat/lab.env; set +a

# 4. the namespace alone first
cd deploy/terraform && terraform init && terraform apply -target=kubernetes_namespace_v1.giodat

# 5. seed the embedder's model and ClamAV's signatures (their downloads break here): create the claims under the
#    names the StatefulSets' volumeClaimTemplates use (they adopt them), fill them from compose's volume and the
#    ClamAV image, then remove the seed pod
docker run --rm -v giodat-dev_embeddings-models:/m:ro --entrypoint tar busybox:1.37 -C /m -cf - . > /tmp/models.tar
docker run --rm --entrypoint tar clamav/clamav:stable -C /var/lib/clamav -cf - . > /tmp/clamav.tar
kubectl -n giodat apply -f - <<'YAML'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: models-embeddings-0, labels: {app: embeddings}}
spec: {accessModes: [ReadWriteOnce], resources: {requests: {storage: 2Gi}}}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: db-clamav-0, labels: {app: clamav}}
spec: {accessModes: [ReadWriteOnce], resources: {requests: {storage: 1Gi}}}
---
apiVersion: v1
kind: Pod
metadata: {name: seed}
spec:
  containers:
    - {name: seed, image: busybox:1.37, command: [sleep, "3600"],
       volumeMounts: [{name: models, mountPath: /models}, {name: clamav, mountPath: /clamav}]}
  volumes:
    - {name: models, persistentVolumeClaim: {claimName: models-embeddings-0}}
    - {name: clamav, persistentVolumeClaim: {claimName: db-clamav-0}}
YAML
kubectl -n giodat wait --for=condition=Ready pod/seed && kubectl -n giodat exec -i seed -- tar -C /models -xf - < /tmp/models.tar \
  && kubectl -n giodat exec -i seed -- tar -C /clamav -xf - < /tmp/clamav.tar \
  && kubectl -n giodat exec seed -- chmod -R a+rwX /models /clamav && kubectl -n giodat delete pod seed

# 6. everything else: 66 objects (67 with the namespace); ~3 min until every pod runs. A saved plan file
#    (-out) holds the secrets in plain text too.
terraform apply
```

**Check it:** `curl -H "Host: api.giodat.test" http://127.0.0.1:8088/readyz` ("ok", every dependency); the
operator console and `api-internal` are not routed (404: invariant 11). The stack tests use compose's ports, so
forward them as in `deploy/k8s/README.md` and pass the JWT key: `E2E_JWT_SECRET=$TF_VAR_jwt_secret make e2e`, then
`make web-e2e` and `make admin-e2e`. Verified 2026-11-11: 30, 13 and 5 passed; a second `terraform plan`: "No
changes".

## The tools

In `~/.local/bin`, each downloaded as its release file and checked against the publisher's SHA-256 list before
use (never a script piped into a shell): kind v0.33.0, kubectl v1.37.2, helm v4.3.1, terraform 1.17.1. For example:

```bash
V=1.17.1; curl -LO https://releases.hashicorp.com/terraform/$V/terraform_${V}_linux_amd64.zip \
  -LO https://releases.hashicorp.com/terraform/$V/terraform_${V}_SHA256SUMS
sha256sum --check --ignore-missing terraform_${V}_SHA256SUMS && unzip terraform_${V}_linux_amd64.zip terraform -d ~/.local/bin
```

The providers are pinned in `.terraform.lock.hcl` (committed): `terraform init` checks their hashes.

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
- **Moving a Secret between owners races:** the old owner's delete and the new owner's create of the same name run
  in parallel, and a delete landing last removes the new Secret. Moving the storage keys from the base to Terraform
  went in two applies: first `-target` the old ones (which also made the new ones, their dependency; checked
  afterwards that all eight held the new keys), then the rest.
- **A new Secret value reaches no running pod:** environment variables are read at start, so the services kept the
  old storage keys until `kubectl rollout restart deployment`; SeaweedFS rolled by itself (its Secret's name
  changed in its spec). The old dev key then got `SignatureDoesNotMatch`.
- **Jobs that delete themselves show as drift:** the setup Jobs remove themselves 10 minutes after finishing
  (`ttlSecondsAfterFinished`), so a later plan wants to create them again; applying runs migrate and the setup
  again, harmlessly (they're idempotent). That is the intended "every deploy migrates".

## Next practice steps

The shared services through operators, one at a time: Elasticsearch through ECK, then Postgres (CloudNativePG),
Kafka (Strimzi). Then remote state (a local S3 bucket), and Argo CD for the app.
