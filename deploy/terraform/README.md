# Terraform on kind: the local production imitation

**Practice, not production.** A 3-node kind cluster, with Terraform owning the platform and the app applied from
our Kustomize manifests (`docs/DESIGN_LOG.md` 32). Compose stays the dev stack and what CI tests; `deploy/k8s`
explains the manifests themselves (written for minikube, the cluster before this one). No `sudo` anywhere; run one stack at a time (`docker compose stop`).

| Layer | Owned by | Where |
|---|---|---|
| The cluster | the kind CLI (production: an infra layer, EKS etc.) | `kind.yaml` |
| Namespace, ingress controller (Traefik) | Terraform | `main.tf` |
| Every credential's value | OpenBao, outside the cluster; ESO makes the Secrets, Reloader restarts their users | `deploy/openbao`, `secrets.tf`, `charts/secrets` |
| Elasticsearch: the ECK operator, the cluster (security and TLS on), one user per job | Terraform (Elastic's charts) | `elasticsearch.tf` |
| Postgres: the CloudNativePG operator, a primary and a replica | Terraform (CloudNativePG's charts) | `postgres.tf` |
| Kafka: the Strimzi operator, one KRaft node | Terraform (Strimzi's chart + our `charts/kafka`) | `kafka.tf` |
| The app (every Deployment, StatefulSet, Job, the Ingress, the extractor's NetworkPolicy) | Kustomize, applied by Terraform | `deploy/k8s/base` via `deploy/k8s/overlays/kind` |

## On another computer (the whole checklist)

1. **Once, with sudo:** Docker (rootless or not) on cgroup v2, for rootless with the `cpu memory pids` controllers
   delegated (`cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers`); the
   kernel modules `ip_tables iptable_nat ip6_tables ip6table_nat` (`lsmod`); the inotify limits (`deploy/k8s/README.md`
   step 1); for rootless Docker on a network whose DNS containers can't reach, `dns` in `~/.config/docker/daemon.json`.
   About 8 CPUs, 24-32 GB RAM, 60 GB free disk.
2. **Tools** into `~/.local/bin`, checksum-checked ("The tools" below): kind, kubectl, helm, terraform; plus uv and
   Node 24 for the stack tests.
3. **The repo:** `git clone` (never copy `.terraform/`, or the other machine's state bucket: they describe its
   cluster). `terraform init` (in the steps below, once the state bucket of step 4 exists) downloads the providers,
   checked against the committed lock file.
4. **The cluster, then OpenBao** (the secret manager; it joins kind's Docker network, so the cluster comes first):
   `kind create cluster --config deploy/terraform/kind.yaml`, then `deploy/openbao/setup.sh` (its own CA, started,
   initialised, unsealed; `~/.config/giodat/openbao/init.json` holds that machine's unseal key and root token: never
   copy it to another machine, never commit it). In every shell that runs Terraform or the CLI:
   `. ~/.config/giodat/openbao/env`. After each reboot, `deploy/openbao/setup.sh` again (it unseals).
   **Then the state bucket:** `deploy/tfstate/setup.sh` (keys, certificate, a versioned bucket on 127.0.0.1:8433), and
   `. ~/.config/giodat/tfstate/env` in the same shells: Terraform keeps its state there, never in a local file.
   **Then the backups store:** `deploy/pgbackups/setup.sh` (after OpenBao: CNPG's key goes there; the store joins
   kind's network, so the cluster first). After each reboot, both setup scripts again.
5. **Compose once** (`make up`, then `docker compose stop`): it builds the app and web images and downloads the
   embedding model into a volume the seed step copies from.
6. **The steps below**, in order. On a good network the nodes pull the public and operator images themselves: only
   the four `giodat*` images need `kind load`. On a poor one, load those too, as archives: the base's (step 2) and
   the operators' (`docker.elastic.co/eck/eck-operator:3.5.0`, `ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1`,
   `ghcr.io/cloudnative-pg/postgresql:16`, `quay.io/strimzi/operator:1.3.1`, `quay.io/strimzi/kafka:1.3.1-kafka-4.2.1`,
   `ghcr.io/cloudnative-pg/plugin-barman-cloud:v0.16.0` and `-sidecar:v0.16.0`; cert-manager's four `quay.io/jetstack/cert-manager-*:v1.21.3`,
   which this Docker couldn't export: `docker exec <node> crictl pull <image>` on each node).

## Up (verified 2026-11-11)

```bash
# 1. the cluster (context kind-lab); kind's own network plugin enforces NetworkPolicies (checked with
#    deploy/k8s/checks: with the deny policy a pod reached nothing, not by name, IP or the internet)
kind create cluster --config deploy/terraform/kind.yaml

# (with ECK: also its operator image, docker.elastic.co/eck/eck-operator:3.5.0, the same way)
# 2. the images, from your local Docker (nothing pulled by the nodes; this network breaks big downloads).
#    The web and adapter images are compose's builds: `make up` once first (then `docker compose stop`).
docker build -t giodat:dev . && docker tag giodat-dev-web:latest giodat-web:dev \
  && docker tag giodat-dev-admin-web:latest giodat-admin-web:dev && docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
# one platform per archive: `kind load docker-image` fails on multi-platform images ("content digest ... not found")
for i in $(grep -h "image:" deploy/k8s/base/*.yaml | awk '{print $NF}' | sort -u); do
  docker save --platform linux/amd64 -o /tmp/img.tar "$i" && kind load image-archive --name lab /tmp/img.tar; done
# after every load (a rebuild too): each node keeps the image it replaced as an `import-<date>` record, ~1.5-2 GB per
# node per apply, never removed (60 GB on 2026-11-12). Drop the records no current image shares; containerd then
# frees what nothing points at. Never prune the untagged `kindest/node` Docker image: the nodes run on it.
for n in $(kind get nodes --name lab); do docker exec -i "$n" sh -s <<'SH'
ctr -n k8s.io images ls | awk 'NR>1 {print $1, $3}' > /root/imgs
awk '$1 !~ /^(docker\.io\/library\/)?import-/ {print $2}' /root/imgs | sort -u > /root/kept
awk '$1 ~ /^(docker\.io\/library\/)?import-/ {print $2, $1}' /root/imgs | sort | join -v1 - /root/kept \
  | awk '{print $2}' | xargs -r ctr -n k8s.io images rm --sync > /dev/null
SH
done
# and Docker's build cache, which every rebuild grows: what wasn't used for two days goes (Docker 29 dropped the
# keep-storage flag)
docker builder prune -f --filter until=48h

# 3. OpenBao's plumbing (and the namespace) first, then its credentials: new random ones on a new machine
. ~/.config/giodat/openbao/env && . ~/.config/giodat/tfstate/env
cd deploy/terraform && terraform init && terraform apply -target=kubernetes_namespace_v1.giodat \
  -target=vault_mount.giodat -target=vault_kubernetes_auth_backend_role.eso -target=vault_kubernetes_auth_backend_config.kind \
  -target=kubernetes_cluster_role_binding_v1.eso_token_review -target=kubernetes_config_map_v1.openbao_ca \
  -target=helm_release.external_secrets -target=helm_release.reloader
cd ../.. && python3 deploy/openbao/seed.py && cd deploy/terraform

# 5. seed the embedder's model and ClamAV's signatures (their downloads break here): create the claims under the
#    names the StatefulSets' volumeClaimTemplates use (they adopt them), fill them from compose's volume and the
#    ClamAV image, then remove the seed pod
docker run --rm -v giodat-dev_embeddings-models:/m:ro --entrypoint tar busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec -C /m -cf - . > /tmp/models.tar
docker run --rm --entrypoint tar clamav/clamav:1.5.4@sha256:45fe5149fbee5a46509c9848ef20d0c354b7b2323c9369f285939a37cf33422a -C /var/lib/clamav -cf - . > /tmp/clamav.tar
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
    - {name: seed, image: busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec, command: [sleep, "3600"],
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

**Check it:** `curl --resolve api.giodat.test:8088:127.0.0.1 --cacert <(kubectl -n cert-manager get secret
giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d) https://api.giodat.test:8088/readyz` (HTTPS only: `edge.tf`) ("ok", every dependency); the
operator console and `api-internal` are not routed (404: invariant 11). The stack tests use compose's ports, so
forward them as in `deploy/k8s/README.md` (storage from `seaweedfs-s3`: `seaweedfs` is only a DNS name here, which
port-forward can't use) and pass the JWT key from OpenBao: `E2E_JWT_SECRET=$(docker exec -e BAO_TOKEN
giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth) make e2e`, then
`make web-e2e` and `make admin-e2e`. Verified 2026-11-11 (first apply): 30, 13 and 5 passed (31, 13, 5 since); a second `terraform plan`: "No
changes".

## Elasticsearch through ECK (2026-11-11)

The ECK operator (Elastic's chart, watching only `giodat`) runs an Elasticsearch 8.15 cluster named `giodat` with
security on: no request without a password (401). Each job has its own user, limited to the `chunks*` indices
(invariant 7b; roles in `elasticsearch.tf`):

| User | Pods | May |
|---|---|---|
| `giodat-search` | `api`, `api-internal` | read (search, facets) |
| `giodat-index` | `worker-index` | read, write, refresh (bulk; older versions' chunks out) |
| `giodat-acl` | `worker-acl` | read, update, refresh (`update_by_query`) |
| `giodat-deleter` | `worker-deleter` | read, delete, refresh (`delete_by_query`) |
| `giodat-admin` | the `init-es` Job, `reindex` | everything on the chunk indices |

All may read cluster health (readiness) and the mapping (the embedding model). The base's own Elasticsearch
(security off) is deleted by the overlay; its `elasticsearch` Service selects ECK's pods, so `ES_URL` stays. HTTP is TLS
from ECK's own CA (`ES_URL=https://elasticsearch:9200`; the certificate also names our Service; the six pods mount
the CA, `ES_CA_CERT`); transport between nodes is always TLS.

Checked 2026-11-11: plain HTTP refused (empty reply), HTTPS against the system's CAs refused (certificate not
trusted), with ECK's CA accepted; no password 401; the search user may search (200) but not write, delete or read another index
(403); the deleter may `delete_by_query` but not write; the index user may not create an index; the stack tests pass.

**Reindex** needs the admin user (the APIs' search user may not create indices):

```bash
# the password goes over stdin, never into a command line (those show in `ps`, here and in the pod)
kubectl -n giodat get secret es-user-admin -o jsonpath='{.data.password}' | base64 -d | kubectl -n giodat exec -i deploy/api -- \
  sh -c 'read -r P; ES_USERNAME=giodat-admin ES_PASSWORD="$P" exec python -m giodat reindex --into chunks-v2 --swap'
```

## Postgres through CloudNativePG (2026-11-11)

The CloudNativePG operator runs `giodat-pg`: Postgres 16 (compose's major version), a primary and a streaming
replica; it promotes the replica when the primary goes. The overlay deletes the base's StatefulSet and makes the
`postgres` Service a name (`ExternalName`) for CNPG's `giodat-pg-rw`, a DNS alias for a Service whose stable IP the operator
always routes to the primary, so every `DATABASE_URL` stays. `migrate` still runs as the owner (`postgres`, CNPG's superuser access, the password from
OpenBao's `giodat/postgres`); the services log in as `giodat` (db-login Job, member of `giodat_app`). Backups (base
backups + WAL to the object store) are a later step.

```bash
kubectl -n giodat get cluster.postgresql.cnpg.io giodat-pg      # instances, ready, the current primary
kubectl -n giodat exec giodat-pg-1 -c postgres -- psql -U postgres -d search -c 'select pg_is_in_recovery()'
```

**Failover, measured 2026-11-11** (39 files before and after, the API recovering by itself, the stack tests green
after):
- `kubectl delete pod <primary>` (graceful): the replica took over after **183 s**. Postgres's smart shutdown waits
  for its clients to disconnect, up to CNPG's `smartShutdownTimeout` (180 s); the app's pool keeps its connections.
- `kubectl delete pod <primary> --grace-period=0 --force` (a crash): **20 s**, the API ready after 32 s.

A planned move is `kubectl cnpg promote` (the plugin) or a switchover, not a pod delete.

**Backups** (DESIGN_LOG 40), through the **Barman Cloud plugin** (with cert-manager, both Terraform's; the
cluster's `ObjectStore` is `giodat-pg-backups`): WAL streamed continuously and a base backup daily at 02:00 (from the replica,
`prefer-standby`), kept 7 days, gzip, into `s3://pg-backups/giodat-pg` **outside the cluster** (DESIGN_LOG 51): the
store of `deploy/pgbackups` (its own SeaweedFS on kind's Docker network, HTTPS with its own CA, reached as
`https://pgbackups:8433`; on this machine `https://127.0.0.1:8435`), with CNPG's own key there (OpenBao's
`giodat/pgbackups`). Losing the cluster no longer loses its backups; a real deployment puts them in another account
or region, with object lock. **After the first apply**, once archiving works, take a
base backup and run the restore drill (`docs/RUNBOOK.md` "Postgres lost"): verified 2026-11-11, a new cluster
recovered in 41 s with every count equal and a row written after the base backup. Moved from CNPG's built-in method (gone in 1.31) to the plugin on
2026-11-11: archiving through its sidecar, a base backup through it, and the drill restored from it, every count equal.
cert-manager's images couldn't be exported from this Docker for one platform: the kind nodes pulled them
(`docker exec <node> crictl pull ...`). **Deleted data outlives its delete in the backups:** a deleted file's rows, a purged user's records stay
restorable for the retention (7 days) through the base backups and the WAL (security class 9); a restore brings them
back as records whose bytes are gone (RUNBOOK). Shorten the retention if that window is too long. The measurements above
were with `postgres` selecting the primary's pod directly (headless: clients could get its old IP from DNS for a
while); it's a name for `giodat-pg-rw` since: the same crash, the API ready after 28 s (32 s before). CNPG's owner role `search` (its password in `giodat-pg-app`) is set
`NOLOGIN`: nothing uses it.

## Kafka through Strimzi (2026-11-11)

The Strimzi operator runs `giodat`: Kafka 4.2.1, one KRaft node that is both controller and broker (compose's
shape, replication factor 1), plain listener on 9092 (no auth yet: STATUS). Its custom resources (`Kafka`,
`KafkaNodePool`) are a small chart in the repo, `charts/kafka`, which Terraform installs with `helm_release`: a
`kubernetes_manifest` would need Strimzi's CRDs at plan time, before the operator that brings them exists. The
overlay deletes the base's StatefulSet and makes the `kafka` Service a name for `giodat-kafka-bootstrap`, so
brokers advertise their own pod names.

**Hardened** (DESIGN_LOG 41): every client logs in on `kafka:9093` as its own user (SCRAM-SHA-512) over TLS from
Strimzi's CA, and each user's ACLs allow only its topics and consumer group: who may do what is `kafka/access.json`,
the one definition (Terraform passes it to `charts/kafka`; compose's turn is next). Topics are `KafkaTopic` resources
(the overlay drops the init-topics Job); users are `KafkaUser` resources, their passwords generated by Strimzi's user
operator into a Secret of the same name. SeaweedFS can't log in (its notifier has no SASL): `9092` is its own
listener, reachable only from its pod (Strimzi's NetworkPolicy) and the anonymous user may only write
`seaweedfs_filer` (granted by the `kafka-anonymous-acl` job as `giodat-admin`, the one superuser). Checked
2026-11-11: the scan worker reads its topic and is refused another's topic, another's group and writing a stage
topic, can't reach 9092; a wrong password gets nowhere; the anonymous user is refused a stage topic and reading
SeaweedFS's; the stack tests pass.

```bash
kubectl -n giodat get kafka,kafkanodepool          # ready, version; the node pool's replicas
```

## Credentials: OpenBao, ESO, Reloader (2026-11-11)

Every credential's value lives in **OpenBao** (`deploy/openbao`: its own container outside kind and compose, TLS from
the lab's CA, raft storage, an audit log of every request in `docker logs giodat-openbao-openbao-1`), in a versioned
key-value store `giodat/`: `postgres` (owner, app), `api-auth`, `web-auth`, `storage` (one key per identity), `pgbackups` (CNPG's key at the backups store), `elasticsearch`. The **External Secrets Operator** logs in with its own Kubernetes service account (OpenBao
checks it with the cluster's API; its policy: read `giodat/*`) and makes each Secret from them (`charts/secrets`,
refreshed every minute, composite values like the database URLs and SeaweedFS's identities built by its templates).
**Reloader** restarts the workloads whose Secret changed. Terraform sets up that plumbing and holds no value: its state
has none. Kafka's passwords stay Strimzi's (generated in the cluster).

Rotating is a change in OpenBao, nothing else (`docs/RUNBOOK.md` "Rotating credentials"): checked 2026-11-11 with the
Elasticsearch search user: `bao kv patch` → the Secret updated 6 s later → Reloader restarted the two APIs (and only
them) → running with the new password 12 s after the change, the old one refused.

Who can do what in OpenBao: the root token and the unseal key (`~/.config/giodat/openbao/init.json`, your user only)
can do everything; ESO may read `giodat/*`. Lab shortcuts: one unseal key on disk (production: auto-unseal by a
KMS/HSM), the root token in use (production: revoked after setup; people log in through the IdP, Terraform with its
own limited role).

## The state: an S3 bucket (2026-11-11)

Terraform's state is in the bucket `tfstate` (`kind-lab/terraform.tfstate`) of its own SeaweedFS (`deploy/tfstate`,
DESIGN_LOG 43): outside the cluster, which it describes (a state inside it would go with it), and outside compose.
HTTPS with its own certificate, published on 127.0.0.1 only; two keys in `~/.config/giodat/tfstate` (your user only):
`admin` for `setup.sh` and `terraform` for the state, both for this bucket only. Every write keeps the previous
version (versioning), and a run holds a lock file next to the state: a second `terraform plan` or `apply` meanwhile
stops with "Error acquiring the state lock" (checked). Recovering a state: `docs/RUNBOOK.md` "Terraform's state".

## Redis: Valkey with a password (2026-11-11)

The base's Redis (a Deployment, no password) is replaced on kind by Valkey 9.1 through its official chart
(`redis.tf`, DESIGN_LOG 44): the open-source fork, the same protocol (compose keeps `redis:7`). It requires a password
(the ACL user `default`), from OpenBao's `giodat/redis`: ESO makes `redis-auth` (Valkey's) and `redis-url` (the
clients' `REDIS_URL`). No persistence, 256 MB, `volatile-ttl`: it holds only rate-limit counters, the identity
broadcast and the OIDC refresh cache. Checked: no password and a wrong one refused; the stack tests; a rotation in
OpenBao reached Valkey and its clients (the old password refused).

## SeaweedFS: the official chart (2026-11-11)

The base's single `weed server` pod is replaced on kind by the official chart (`seaweedfs.tf`, DESIGN_LOG 45): master,
volume server, filer and S3 gateway as their own pods, one each (claims of 1, 4 and 1 GiB); `seaweedfs` is a name for
the gateway (`seaweedfs-s3`), so the app, `files-proxy`, `init-buckets` and the Postgres backups are unchanged. Keys:
ESO's `seaweedfs-identities` (OpenBao), key `seaweedfs_s3_config`; the filer's Kafka notifications from
`seaweedfs/notification.toml`, admitted on Kafka's 9092 by the filer's labels. Not the chart's defaults: every pod as the image's own user (uid 1000, RuntimeDefault seccomp, no privilege
escalation, no capabilities); no ClusterRole
(its default lets the pods create and delete pods in every namespace, for a resize job, off too) and no API token in
the pods. Moved with an S3-level copy (1,495 objects, 420 MB, each read back and compared by SHA-256), then the
switch; checked: the stack tests, uploads finalized by their events (the reconciler finalized none), a fresh base
backup and the restore drill (every count equal, a row written after the backup restored).

## Postgres connections: PgBouncer and replica reads (2026-11-11)

The services connect through CNPG's Pooler `giodat-pg-pooler-rw` (PgBouncer 1.25.1, transaction mode, two pods;
`postgres.tf`, DESIGN_LOG 47): app-db's `url`. The APIs read the audit log, usage and tenant stats from any ready
instance (`giodat-pg-r`: app-db's `read_url`, `DATABASE_READ_URL`). The statement timeout is the login role's
(`db-login`: PgBouncer refuses the per-connection one). `migrate` and `db-login` use `postgres`, the primary directly.

## Upgrade drill (2026-11-18)

`make kind-upgrade-drill [PREVIOUS=<ref>]` (DESIGN_LOG 59): under traffic (signed-in API reads among it), the app goes
back to the previous release's images (default: Gitea's `main`), which then run on this release's schema, and
`make kind-up` brings this tree back; one failed request fails it. Run it before pushing a release to `main`. The
previous release must run on kind (its hardening, Elasticsearch over TLS): one before 9fb9aeb (2026-11-12) can't, so
Gitea's `main` of 2026-11-07 couldn't (pass `PREVIOUS=`). Reads only; `migrate` isn't exercised (DESIGN_LOG 59).

## GitOps: Argo CD (2026-11-18)

`argocd.tf`: Argo CD deploys the app (the overlay) from the `lab` branch of the lab's Gitea, auto-sync with prune and
self-heal; Terraform no longer applies it. `make kind-up` builds and pushes the images, commits this tree (committed
or not) on top of HEAD with the overlay's images pinned to their digests, force-pushes it as `lab`, applies
Terraform, and waits until Argo has synced that commit and everything is healthy. Your branch, index and working tree
aren't touched; `main` isn't pushed. The setup Jobs are hooks: `db-login` and `migrate` before the rollout,
`init-buckets` and `init-es` during it. Argo's project allows only `giodat` and `monitoring` and the kinds the overlay
renders. A kubectl change to the app's resources is reverted within seconds: pause auto-sync for an experiment
(RUNBOOK). The UI: `kubectl -n argocd port-forward svc/argocd-server 8090:80`, user `admin`, password from the
`argocd-initial-admin-secret` Secret. kube-proxy runs in nftables mode (DESIGN_LOG 58).

## Logs: Loki and Alloy (2026-11-18)

`logging.tf`: every pod's logs, every namespace, in Loki (one process with its own 5 GiB volume, kept 7 days), so a
pod a rollout replaced, or one that crashed, can still be read. Alloy runs on every node, the control plane too, and
tails the kubelet's files (`/var/log/pods`); its account may only list pods (the chart's default reads every Secret
in the cluster). Labels: `namespace`, `app`, `pod`, `container`; the app's JSON fields are parsed when you query.
In Grafana (Explore, data source Loki), or `kubectl -n monitoring port-forward svc/loki 3100:3100`:

    {namespace="giodat", app="api"} | json | trace_id="<the X-Request-Id of a response>"
    {namespace="giodat"} | json | level="error"

A trace id follows a request through the outbox into the workers, so one query shows a file's whole path.

## Monitoring: kube-prometheus-stack (2026-11-12)

Compose's Prometheus had no counterpart here: no alert fired on kind. `monitoring.tf` installs kube-prometheus-stack
93.2.2 in `monitoring` (the Prometheus Operator, Prometheus 3.16.0 with 7 days on a 5 GiB volume, Alertmanager,
Grafana, kube-state-metrics, node-exporter) and metrics-server in `kube-system` (`kubectl top`). The alert rules are
compose's file, `observability/alerts.yml`, loaded as it is; `WorkerDown` also reads kube-state-metrics, because a
worker without a pod leaves no target to report down. The overlay's `monitoring.yaml` names what it scrapes with
compose's job names (`api`, `workers`, and `kafka`: Strimzi's Kafka Exporter, switched on in `charts/kafka`), and
lets only Prometheus's pods reach the metrics port; inside `monitoring` only Prometheus, Alertmanager, Grafana and
Alloy (pushing logs) open connections, so no pod elsewhere reaches Alertmanager's unauthenticated API (a silence would mute the security
alerts). node-exporter runs on the host network, as its chart requires: no policy applies to it. The scheduler,
controller manager, etcd and kube-proxy aren't scraped: kind binds them to localhost. Alertmanager mails every alert
(resolved ones too) to `ops@giodat.lab` through the overlay's Mailpit, a mail catcher standing in for the team's
mailbox; the chart's always-on `Watchdog` and `InfoInhibitor` go nowhere, so on a healthy cluster they are the only
alerts firing. Grafana's admin password lives in OpenBao (`grafana`, `admin_password`), read through a store of its own;
Grafana itself reads Secrets in `monitoring` only (its chart's default was every namespace).

Nothing is routed; open a UI with a port-forward:

```bash
kubectl -n monitoring port-forward svc/kps-prometheus 9090:9090        # http://localhost:9090/alerts, /targets
kubectl -n monitoring port-forward svc/kps-alertmanager 9093:9093
kubectl -n monitoring port-forward svc/mailpit 8025:8025               # the alert mails: http://localhost:8025
kubectl -n monitoring port-forward svc/kps-grafana 3030:80             # user admin, password:
. ~/.config/giodat/openbao/env && docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=admin_password grafana
```

Its images, loaded like the others in step 2 on a slow network (`docker pull --platform linux/amd64`, then
`docker save` + `kind load image-archive`): `quay.io/prometheus/prometheus:v3.16.0-distroless`,
`quay.io/prometheus/alertmanager:v0.35.0`, `quay.io/prometheus-operator/prometheus-operator:v0.95.2`,
`quay.io/prometheus-operator/prometheus-config-reloader:v0.95.2`, `docker.io/grafana/grafana:13.3.1-distroless`,
`quay.io/kiwigrid/k8s-sidecar:2.14.3`, `quay.io/prometheus/node-exporter:v1.12.1-distroless`,
`registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.20.0`; Grafana, `registry.k8s.io/metrics-server/
metrics-server:v0.9.0` and `axllent/mailpit:v1.29.6` don't export for one platform from this Docker (a 15 KB archive, "content digest not found"):
`docker exec <node> crictl pull <image>` on each node instead.

## What answers "ask": an outside model service (2026-11-12)

Like a production API (Claude's): the cluster calls an outside service over HTTPS with a key (DESIGN_LOG 55).
`var.llm_backend` picks it (`llm.tf`): `extractive` (the default: quotes the passages, no model), `anthropic`
(Claude's API: put your key in OpenBao first, then apply) or `ollama` (`deploy/llm`, below). The key comes from
OpenBao (`llm`: `anthropic_api_key` / `ollama_api_key`) and reaches `api` and `api-internal` only.

```bash
# Claude:
printf '{"anthropic_api_key": "%s"}' "$KEY" | docker exec -i -e BAO_TOKEN giodat-openbao-openbao-1 bao kv patch -mount=giodat llm -
TF_VAR_llm_backend=anthropic terraform apply
# the local model, outside the cluster: Ollama on an internal network (no internet) behind a gateway (HTTPS with its
# own CA, a bearer key, POST /api/chat only), compose's model read in place (make ollama-seed fills it)
deploy/llm/setup.sh && . ~/.config/giodat/llm/env && terraform apply     # env: TF_VAR_llm_backend=ollama
```

The service runs one answer at a time on this CPU (`ASK_MAX_CONCURRENT=1`, 90 s budget, as compose's local model);
when it's down or busy, ask quotes the passages instead (degraded, never a 500).

## Sign-in: the dev login, or the IdP outside the cluster (2026-11-12)

`var.sso` (`auth.tf`, DESIGN_LOG 57), off by default (the stack tests use the dev login). With it, every app signs in
through the mock IdP outside the cluster, as production signs in through a real one:

```bash
docker compose -f deploy/oidc/docker-compose.yml up -d      # http://oidc.localhost:8090 (browser and pods alike)
TF_VAR_sso=true terraform apply                              # then: make kind-oidc-refresh-check
terraform apply                                              # back to the dev login (make kind-e2e)
```

## Resource limits: 26 GB and 5 CPUs (2026-11-18)

So the host stays responsive, `kind-limits.sh` caps the node containers (control plane 4 GB / 1.5 CPUs, each worker
11 GB / 1.75 CPUs: `docker update`, live, kept across restarts) and tells each kubelet (`systemReserved`), so it offers
pods only what its container may use: Kubernetes refuses or evicts pods before the limit, instead of the kernel killing
processes inside the node (etcd among them). `make kind-up` runs it every time; after `kind create cluster`, run it
once by hand. Heavy runs (`make kind-load-ingest`) take longer under the CPU cap; everyday use doesn't notice.
shortcut: the kubelet's memory-pressure eviction still measures the host, not the container: the reservation keeps
scheduling honest, but a pod far over its request can still meet the kernel's limit first (it kills pods before
the node's own processes); a node image with cgroup-aware accounting would close it.

## Images: the lab's registry and pull-through caches (2026-11-18)

`deploy/registry` (a compose project on kind's network): the lab's own registry (`localhost:5001` here,
`kind-registry:5000` to the nodes), which `make kind-up` pushes the app's images to and the pods pull from (the
overlay's `images`, `imagePullPolicy: Always`), as production pulls from its registry; and pull-through caches for
docker.io, quay.io, ghcr.io and registry.k8s.io: each third-party image crosses the slow link once, then every node
and every rebuilt cluster gets the local copy (measured: 17 s the first pull, 1.7 s the next node). Unused cached
layers expire after 7 days. `kind-registry.sh` points each node's containerd at them (config_path and a hosts.toml
per registry); a cache that's down falls back to the upstream registry. Docker Hub is pulled anonymously (its
limit: 100 pulls per 6 hours, now rarely reached). Digests per build (the stricter production form) come with GitOps
(STATUS: j). Step 2's `kind load` remains only for a cluster created before the registry.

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
# terraform destroy uninstalls cert-manager with its CRDs (their certificates go too) and leaves the chart's
# ObjectStore (a Helm hook) behind: delete it by hand if the cluster stays
```

## What it taught

- **The chart's schema is checked:** Traefik's chart refused `service.type` (it's `service.spec.type` now), so
  the release failed while everything else applied; the next apply created only the release. Terraform keeps going
  where it can and records what it made.
- **Multi-platform images** don't load with `kind load docker-image` from a Docker that holds one platform; an
  archive of `linux/amd64` does.
- **A state store's key can do more than it seems:** SeaweedFS files bucket versioning under `Write`, so Terraform's
  own key can switch versioning off (tried). On AWS a bucket policy denies that; here `setup.sh` re-enables and checks it.
- **A chart's defaults can grant more than the service needs:** SeaweedFS's gave its pods create/delete on pods in
  every namespace; read the rendered RBAC (`helm template`) before installing, switch off what you don't use.
- **A volume's files keep the user that wrote them:** the chart starts `weed` as root (not through the image's
  entrypoint, which drops to `seaweed`), so moving the pods to uid 1000 crash-looped the master on its own files.
  kind's volumes are host directories, which ignore `fsGroup`: a one-off root pod per volume ran `chown -R 1000:1000`
  (new volumes are world-writable, so a fresh lab needs nothing). Plan the user before the data exists.
- **WAL archiving lags:** a restore taken right after a write misses it until its segment is archived (here up to
  ~2 min). The first drill after the move "lost" its marker row for that reason; wait for the segment in the bucket.
- **Secrets in Terraform:** `sensitive` hides them in plans, not in the state: `terraform.tfstate` held them in
  plain text, and the shell's umask (0002) made it readable by every local user. Since DESIGN_LOG 42 Terraform holds
  none: OpenBao does, and the state is safe to keep anywhere.
- **Handing a resource to another owner without downtime:** `removed { lifecycle { destroy = false } }` makes Terraform
  forget a resource and leave it; ESO took the live Secrets over with the same values (imported from the old file).
- **An operator setting can mean the opposite of what it reads like:** Reloader with `watchGlobally: false` watched only
  its own namespace, so a rotation reached the Secret but no pod restarted (the APIs kept the old password: search
  down until a restart). `watchGlobally: true` with a namespace selector watches ours only. Test the whole chain.
- **Who owns what:** the overlay deletes the base's namespace and credential Secrets, so each object has one owner;
  a Secret in both would flip between two values on every apply.
- **Moving a Secret between owners races:** the old owner's delete and the new owner's create of the same name run
  in parallel, and a delete landing last removes the new Secret. Moving the storage keys from the base to Terraform
  went in two applies: first `-target` the old ones (which also made the new ones, their dependency; checked
  afterwards that all eight held the new keys), then the rest.
- **A new Secret value reaches no running pod:** environment variables are read at start, so the services kept the
  old storage keys until `kubectl rollout restart deployment`; SeaweedFS rolled by itself (its Secret's name
  changed in its spec). The old dev key then got `SignatureDoesNotMatch`.
- **A chart names things its own way:** `eck-elasticsearch` called the cluster `<release>-eck-elasticsearch`, so the
  Service selected no pods; `fullnameOverride` fixed it. Read what a chart renders (`helm template`) before
  pointing anything at its names.
- **Least privilege finds the calls you forgot:** the roles allowed the writes but not the `_refresh` the
  `*_by_query` calls make first (that takes `maintenance`); sharing failed with 403 and the stack test caught it.
  Elasticsearch re-read the roles Secret within about a minute, no restart.
- **The image is part of the change:** the cluster ran a `giodat:dev` built before the credentials code, so the
  app sent none (401) though its pods had them. Rebuild, `kind load`, restart.
- **An operator can undo what it doesn't own:** Strimzi's user operator removes the ACLs of principals that have no
  `KafkaUser`, so the anonymous ACL vanished within minutes and SeaweedFS's events were refused (uploads still
  finished: `complete` queues the check itself, but the storage event no longer raced ahead, which a stack test
  noticed). `STRIMZI_IGNORED_USERS_PATTERN=^ANONYMOUS$` on the user operator. Look at what an operator reconciles
  before adding things next to it.
- **Least privilege meets protocol details:** an idempotent producer asks for a producer id, which needs write rights
  (or `IdempotentWrite`); the APIs only ping, so they no longer make a producer at all (an admin client pings).
- **A local chart changes only with its version:** Terraform compares the chart's version, not its files: bump it.
- **Jobs that delete themselves show as drift:** the setup Jobs remove themselves 10 minutes after finishing
  (`ttlSecondsAfterFinished`), so a later plan wants to create them again; applying runs migrate and the setup
  again, harmlessly (they're idempotent). That is the intended "every deploy migrates".

## Next practice steps

Kafka: the same logins and ACLs in compose (from `kafka/access.json`); three brokers. Postgres: backups outside the cluster. Then remote state (a local S3 bucket), and Argo CD for the app.
