# Kubernetes practice sandbox (minikube)

**Practice, not production.** A local cluster to learn Kubernetes on this project; Docker Compose stays the dev
stack and what CI's stack tests use. Nothing here is supported or tested in CI yet. The rules still apply: the
invariants in `CLAUDE.md` (credentials per service, the no-egress extractor of `docs/DESIGN_LOG.md` 28) hold here
too.

## Step 1: the cluster (done 2026-11-06)

minikube v1.39 (rootless Docker driver, containerd), Kubernetes v1.37, Calico (it enforces NetworkPolicies; the
extractor's isolation depends on that), add-ons ingress, metrics-server and dashboard.

```bash
# once per machine: local clusters need more inotify instances than Ubuntu's default 128 (else kube-proxy fails
# with "too many open files" and Calico can't reach the API)
printf 'fs.inotify.max_user_instances = 1024\nfs.inotify.max_user_watches = 524288\n' | sudo tee /etc/sysctl.d/99-inotify.conf
sudo sysctl --system

minikube config set rootless true && minikube config set driver docker
minikube start -p giodat --container-runtime=containerd --cni=calico --cpus=4 --memory=10g
minikube -p giodat addons enable ingress && minikube -p giodat addons enable metrics-server \
  && minikube -p giodat addons enable dashboard
```

Stop the compose stack (`docker compose stop`) while you work here if memory is tight; `minikube -p giodat stop`
pauses the cluster, `minikube -p giodat start` resumes it.

**Check that NetworkPolicies are enforced** (proven 2026-11-06: with the deny policy the client reached nothing,
not by name, not by IP, not the internet; without it, everything):

```bash
kubectl apply -f deploy/k8s/checks/networkpolicy-check.yaml
kubectl -n np-check wait --for=condition=Ready pod/web pod/client
kubectl -n np-check exec client -- wget -q -T 5 -O - http://web:8080/   # "hello"
kubectl apply -f deploy/k8s/checks/networkpolicy-deny.yaml
kubectl -n np-check exec client -- wget -q -T 5 -O - http://web:8080/   # fails: no egress, not even DNS
kubectl delete namespace np-check
```

**Look around:** `kubectl get pods -A`, `kubectl describe pod <name> -n <ns>`, `kubectl logs <pod> -n <ns>`,
`kubectl top pods -A` (metrics-server), `minikube -p giodat dashboard` (opens the web dashboard).

## Step 2: the core (done 2026-11-06)

The API answers `/readyz` in the cluster on a migrated Postgres (`deploy/k8s/base/`, every file commented):

```bash
docker build -t giodat:dev . && minikube -p giodat image load giodat:dev
kubectl apply -k deploy/k8s/base
kubectl -n giodat get pods                      # postgres-0 and api Running, migrate and db-login Completed
kubectl -n giodat port-forward svc/api 8000:8000 &
curl localhost:8000/readyz                      # 200, "degraded" until step 3 (only Postgres is required)
```

Verified: `/readyz` 200 with Postgres ok; a dev-token request (`python -m giodat token ...` with the API's
`JWT_*` values) to `/v1/me` and `/v1/files` answers 200; the API connects as `giodat`, only in `giodat_app`;
migrations 1-11 applied.

What it taught:
- **No `depends_on`:** everything starts at once; the Jobs retry with back-off until Postgres (migrate) and the role
  migration 011 creates (db-login) exist. Their RESTARTS column shows it (5-6 each on the first apply).
- **`runAsNonRoot` needs a numeric user:** the image says `USER app`, which Kubernetes can't verify, so the pod
  refused to start (`CreateContainerConfigError`) until `runAsUser: 1000` (app's uid) was set.
- **Liveness vs readiness:** `/healthz` (process alive; failing restarts the container) never touches dependencies,
  so a database outage doesn't restart the API; `/readyz` only takes the pod out of the Service.
- **Secrets are base64, not encrypted;** the dev values here are compose's, practice only.

The original brief, for reference:

1. **A namespace** `giodat`.
2. **Postgres:** a StatefulSet (image `postgres:16`, a PersistentVolumeClaim for `/var/lib/postgresql/data`, the
   owner's password from a Secret), a Service `postgres` on 5432, a readiness probe (`pg_isready`).
3. **The schema:** a Job running `python -m giodat migrate` as the owner (compose: the `migrate` service), then one
   creating the services' login (compose: `init-db-roles`: `giodat` in role `giodat_app`).
4. **The API:** a Deployment (`python -m giodat api --port 8000`) with its environment from compose's `api` service
   (`DATABASE_URL` as the `giodat` login, from a Secret; the rest may wait: Kafka, storage and Elasticsearch are
   step 3, and `/readyz` only requires Postgres), liveness `/healthz` and readiness `/readyz` probes, a Service.
5. **Check it:** `kubectl -n giodat port-forward svc/api 8000:8000`, then `curl localhost:8000/readyz`.

**The image:** compose builds it; load it into the cluster (minikube doesn't see your Docker's images):

```bash
docker build -t giodat:dev . && minikube -p giodat image load giodat:dev
# in the manifests: image: giodat:dev, imagePullPolicy: Never (it's only local)
```

Things to notice on the way: why a StatefulSet and not a Deployment for Postgres; what happens to the API's
readiness while Postgres is down (`kubectl scale statefulset postgres --replicas=0`); how a Job differs from a pod.

## The extractor (done 2026-11-06, ahead of step 3)

`deploy/k8s/base/extractor.yaml`: its own pod (not a sidecar: DESIGN_LOG 28) serving `tcp://0.0.0.0:9000`, a
Service `extractor`, and a NetworkPolicy with no egress and ingress only from pods labelled `role: extract-worker`.
No Kubernetes API token, no other services' addresses in its environment, the runtime's seccomp filter,
read-only filesystem but an in-memory `/tmp`, no capabilities, non-root. The label is the gate: anyone who
may create pods in the namespace can wear it (fine here; production restricts who creates pods: RBAC or
admission). Extract workers
(step 3) get `EXTRACT_SOCKET=tcp://extractor:9000` and the label. Not here: gVisor (production's `runsc`).

Proven 2026-11-06 (rerun after changing the policy):

```bash
PROBE='from giodat.adapters.extractors import SandboxedExtractor
x = SandboxedExtractor(timeout_s=30, socket_path="tcp://extractor:9000"); x.ping(5)
print(x.extract(b"hello over TCP", "text/plain").pages)'
# an extract worker: prints ['hello over TCP']
kubectl -n giodat run probe --image=giodat:dev --image-pull-policy=Never --restart=Never --rm -i \
  --labels=role=extract-worker --command -- python -c "$PROBE"
# any other pod: TimeoutError
kubectl -n giodat run probe --image=giodat:dev --image-pull-policy=Never --restart=Never --rm -i \
  --command -- python -c "$PROBE"
# the extractor itself reaches nothing: DNS, the API, Postgres and the internet all fail
kubectl -n giodat exec deploy/extractor -- python -c "import socket; socket.create_connection(('1.1.1.1', 443), 5)"
```

## Later steps

3. The pipeline: Kafka, Redis, SeaweedFS, ClamAV, the embedder (with the model pre-loaded: `docs/RUNBOOK.md`
   "Embedding service down") and the workers (extract workers labelled `role: extract-worker`, see above).
4. The web apps and an Ingress; `make e2e` against the cluster.
