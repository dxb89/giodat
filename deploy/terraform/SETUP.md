# Setting up the kind dev stack on a new machine, step by step

This guide takes a fresh Linux machine to a running kind dev stack with the stack tests passing. Do the parts in
order. Each one says what it does, the commands, and how to check it worked before going on. What each piece is and
why it's built that way: `README.md` in this folder and `docs/adr/`. Recovering from an outage:
`docs/RUNBOOK.md`.

> **How current this is.** Parts 6 and 8-11 were walked on 2026-11-18 by deleting the lab's cluster and building it
> again from this guide (the outside services, Terraform's state and Gitea kept): it found four things, all fixed
> here and in the repo (the seed pod's chmod, SeaweedFS needing the `kafka` name before the app existed, the setup
> Jobs waiting for accounts the sync hadn't made, Postgres's backups needing a new generation). Parts 1-5 and 7 on
> an empty machine (a new OpenBao, a new state) were last walked on 2026-11-11. If a step fails, look in "When
> something goes wrong" at the end, then the RUNBOOK.

Conventions: `$` lines run as your normal user. Lines with `sudo` are the only ones that change the system. The repo
is cloned at `~/Documents/giodat` (any path works; use yours wherever this guide writes it).

---

## Part 0: what the machine needs

| | Minimum | This guide was measured on |
|---|---|---|
| CPU | 6 cores (8 is comfortable) | 6 |
| RAM | 32 GB | 30 GB |
| Free disk | 150 GB | 295 GB disk |
| OS | a recent Linux with systemd and cgroup v2 | Ubuntu 26.04 |
| Network | internet for the first downloads; it may be slow (the lab caches what it pulls) | slow |

Kind itself is capped at 26 GB and 5 CPUs (`kind-limits.sh`) so the desktop stays usable. On a machine with less
RAM, lower the numbers in `deploy/terraform/kind-limits.sh` before Part 6: the script refuses a cap the host can't
hold. Three-node Kafka and Elasticsearch don't fit this size (STATUS k): the lab runs one of each.

---

## Part 1: the system (the only part with sudo)

Do these once. Then log out and back in, so your session picks up the changes.

### 1.1 Packages

```bash
sudo apt-get update
sudo apt-get install -y git curl unzip ca-certificates uidmap dbus-user-session slirp4netns python3
```

### 1.2 Docker, rootless

The lab runs on **rootless** Docker: your user's own Docker, no root daemon. Install Docker from Docker's apt
repository (https://docs.docker.com/engine/install/ubuntu/), with the packages
`docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin docker-ce-rootless-extras`.
Tested with Docker 29.8.2 and Compose 5.5.1. Then switch to rootless:

```bash
sudo systemctl disable --now docker.service docker.socket     # the root daemon off (rootless replaces it)
dockerd-rootless-setuptool.sh install                         # as your user, no sudo
systemctl --user enable --now docker
sudo loginctl enable-linger "$USER"                           # your Docker keeps running when you log out
echo 'export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock' >> ~/.bashrc
```

### 1.3 Let rootless containers use cgroups (kind needs this)

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=yes\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
```

### 1.4 Kernel modules and limits

```bash
# iptables modules kind's nodes use (loaded now and at every boot)
printf 'ip_tables\niptable_nat\nip6_tables\nip6table_nat\n' | sudo tee /etc/modules-load.d/kind.conf
sudo modprobe -a ip_tables iptable_nat ip6_tables ip6table_nat
# local clusters need more inotify instances than the default 128 (else kube-proxy fails: "too many open files")
printf 'fs.inotify.max_user_instances = 1024\nfs.inotify.max_user_watches = 524288\n' | sudo tee /etc/sysctl.d/99-inotify.conf
# rootless Docker uses one kernel key per container; the default quota (200) runs out with this many containers
printf 'kernel.keys.maxkeys = 2000\nkernel.keys.maxbytes = 200000\n' | sudo tee /etc/sysctl.d/90-rootless-docker-keys.conf
sudo sysctl --system
```

### 1.5 The name `gitea`

Argo CD in the cluster and git on your machine both reach the lab's Gitea as `http://gitea:8080`:

```bash
echo '127.0.0.1 gitea' | sudo tee -a /etc/hosts
```

**Now log out and log back in.**

### Check Part 1

```bash
docker info --format 'rootless={{.SecurityOptions}} cgroup={{.CgroupVersion}}'   # shows name=rootless, cgroup=2
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers   # lists cpu memory pids
sysctl fs.inotify.max_user_instances kernel.keys.maxkeys                          # 1024, 2000
docker run --rm busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec nslookup github.com                                       # a name resolves inside a container
```

If the last command can't resolve names, the containers can't reach your network's DNS. Give Docker public
resolvers, then restart it:

```bash
mkdir -p ~/.config/docker && printf '{\n  "dns": ["1.1.1.1", "8.8.8.8"]\n}\n' > ~/.config/docker/daemon.json
systemctl --user restart docker
```

---

## Part 2: the tools (into ~/.local/bin, no sudo)

Each tool is downloaded as its release file and checked against its publisher's checksum before use. Never pipe a
script into a shell. Make sure `~/.local/bin` is on your `PATH` (`echo $PATH`; Ubuntu adds it once the folder exists
and you log in again).

```bash
mkdir -p ~/.local/bin && cd /tmp

# kind v0.33.0
curl -LO https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 \
     -LO https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64.sha256sum
sha256sum -c kind-linux-amd64.sha256sum && install -m 755 kind-linux-amd64 ~/.local/bin/kind

# kubectl v1.37.2
curl -LO https://dl.k8s.io/release/v1.37.2/bin/linux/amd64/kubectl \
     -LO https://dl.k8s.io/release/v1.37.2/bin/linux/amd64/kubectl.sha256
echo "$(cat kubectl.sha256)  kubectl" | sha256sum -c && install -m 755 kubectl ~/.local/bin/kubectl

# helm v4.3.1
curl -LO https://get.helm.sh/helm-v4.3.1-linux-amd64.tar.gz -LO https://get.helm.sh/helm-v4.3.1-linux-amd64.tar.gz.sha256sum
sha256sum -c helm-v4.3.1-linux-amd64.tar.gz.sha256sum && tar xzf helm-v4.3.1-linux-amd64.tar.gz \
  && install -m 755 linux-amd64/helm ~/.local/bin/helm

# terraform 1.17.1
V=1.17.1; curl -LO https://releases.hashicorp.com/terraform/$V/terraform_${V}_linux_amd64.zip \
  -LO https://releases.hashicorp.com/terraform/$V/terraform_${V}_SHA256SUMS
sha256sum --check --ignore-missing terraform_${V}_SHA256SUMS && unzip -o terraform_${V}_linux_amd64.zip terraform -d ~/.local/bin

# uv 0.12.19 (Python's package manager; it fetches Python 3.14 for the repo by itself)
V=0.12.19; curl -LO https://github.com/astral-sh/uv/releases/download/$V/uv-x86_64-unknown-linux-gnu.tar.gz \
  -LO https://github.com/astral-sh/uv/releases/download/$V/uv-x86_64-unknown-linux-gnu.tar.gz.sha256
sha256sum -c uv-x86_64-unknown-linux-gnu.tar.gz.sha256 && tar xzf uv-x86_64-unknown-linux-gnu.tar.gz \
  && install -m 755 uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx ~/.local/bin/
```

**Node.js 24** (for the web apps' tests): install it with nvm (https://github.com/nvm-sh/nvm, read its install
script before running it), then `nvm install 24`. Tested with Node 24.22.1 and npm 12.2.1.

### Check Part 2

```bash
kind version; kubectl version --client; helm version --short; terraform version; uv --version; node --version
```

---

## Part 3: Gitea, the lab's Git server

Argo CD deploys the app from a branch called `lab` in this Gitea, and `make kind-up` pushes that branch. Gitea runs
in its own compose project outside the repo, on this machine only.

### 3.1 Start it

```bash
mkdir -p ~/gitea && cd ~/gitea
cat > docker-compose.yml <<'EOF'
volumes:
  gitea-data:
  gitea-config:
services:
  server:
    image: docker.gitea.com/gitea:28.3.0-rootless
    restart: always
    volumes:
      - gitea-data:/var/lib/gitea
      - gitea-config:/etc/gitea
    environment:
      GITEA__server__HTTP_PORT: "8080"                 # the same port inside and out: http://gitea:8080 everywhere
      GITEA__server__ROOT_URL: http://gitea:8080/
      GITEA__service__DISABLE_REGISTRATION: "true"     # single user: no sign-ups
    networks:
      default:
        aliases: [gitea]
    ports:
      - "127.0.0.1:8080:8080"                          # this machine only
EOF
docker compose up -d
```

The container is named `gitea-server-1`. Keep that name: `make kind-up` connects it to kind's network under it.

### 3.2 First setup in the browser

Open http://gitea:8080, accept the defaults on the install page (the database: SQLite3), and install. Then create
your user from the command line (registration is off):

```bash
docker exec -it gitea-server-1 gitea admin user create --admin --username bach --email you@example.test --password 'choose-one' --must-change-password=false
```

The user name **`bach`** is what `deploy/terraform/argocd.tf` reads from (`http://gitea:8080/bach/giodat.git`). If
you pick another name, change `app_repo` in `argocd.tf` (and its test in `tests/unit/test_deploy_config.py`) to match.

### 3.3 The repository and a token

1. Sign in as `bach`, click **+ → New Repository**, name it `giodat`, make it **public** (Argo CD reads it without a
   password; Gitea only listens on this machine), and don't add any files.
2. **Settings → Applications → Generate New Token**, with the scope *repository: read and write*. Copy the token.

### Check Part 3

http://gitea:8080/bach/giodat shows an empty repository.

---

## Part 4: the code

### 4.1 Get the repository onto this machine

From the old machine (its Gitea listens only there), make a bundle, copy it over, and clone from it:

```bash
# on the old machine
cd ~/Documents/giodat && git bundle create /tmp/giodat.bundle --all
# copy /tmp/giodat.bundle to the new machine (scp, a USB stick...), then on the new machine:
mkdir -p ~/Documents && git clone /path/to/giodat.bundle ~/Documents/giodat
```

Never copy `deploy/terraform/.terraform/`, `~/.config/giodat/` or the old machine's Docker volumes: they describe
the old machine's cluster and hold its secrets. Everything here is made fresh.

### 4.2 Point it at the new Gitea and push

```bash
cd ~/Documents/giodat
git remote set-url origin http://gitea:8080/bach/giodat.git 2>/dev/null || git remote add origin http://gitea:8080/bach/giodat.git
git config credential.helper store            # git keeps the token in ~/.git-credentials (your user only)
git push -u origin main                       # user: bach, password: the token from 3.3
```

`make kind-up` pushes the `lab` branch without asking. Everything else (`main`, tags) is pushed only when you do it.

### 4.3 The project's dependencies

```bash
uv sync                                       # Python 3.14 and the locked packages, into .venv
npm install                                   # the web workspaces
cd apps/web && npx playwright install chromium && cd ../..
cd apps/web && sudo env "PATH=$PATH" npx playwright install-deps chromium && cd ../..   # the browser's system libraries, once
```

### Check Part 4

```bash
uv run pytest tests/unit -q -p no:cacheprovider     # passes, a Postgres from testcontainers (a few skips are fine)
make lint && make typecheck                                                     # "All checks passed!" twice
```

---

## Part 5: compose, once (it builds the images and fetches the models)

Kind is the dev stack, but its first build reuses compose's: the web apps' and the adapter's images, and two
downloads the cluster can't make over a slow link (the embedding model, and optionally the local language model).

```bash
make up                                       # builds everything and starts compose; the first time takes long
curl -s localhost:8000/readyz                 # "status":"ok" once everything is up (ClamAV needs a few minutes)
```

**If the embedding model's download keeps breaking** (`docker compose logs embeddings` shows "error decoding
response body"), fetch the file by hand: `docs/RUNBOOK.md` "Embedding service down".

**Optional, a local model for "ask"** (otherwise ask quotes the passages it found, no model): install Ollama on the
host (https://ollama.com), then:

```bash
ollama pull ministral-3:3b                    # ~3 GB
make ollama-seed                              # copies it into compose's ollama-models volume (the lab reads it there)
```

Then stop compose (**only one stack runs at a time**: this machine can't hold both):

```bash
docker compose stop
```

### Check Part 5

```bash
docker volume ls | grep -E "giodat-dev_(embeddings-models|ollama-models)"     # the model volumes exist
docker images | grep -E "giodat-dev-(web|admin-web|s3-event-adapter)"          # compose's builds exist
```

---

## Part 6: the cluster

```bash
cd ~/Documents/giodat
kind create cluster --config deploy/terraform/kind.yaml      # three nodes: lab-control-plane, lab-worker, lab-worker2
kubectl config use-context kind-lab
deploy/terraform/kind-limits.sh                              # caps kind at 26 GB / 5 CPUs (lower it first if needed)
```

**Kind's network address.** The network policies name kind's Docker network (the model service and the IdP live on
it). Docker chooses its range per machine, so check it:

```bash
docker network inspect kind -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}'    # e.g. 172.21.0.0/16 (and an IPv6 one)
grep -n "cidr: 172" deploy/k8s/overlays/kind/networkpolicies.yaml
```

If the IPv4 range differs, put yours in both `cidr:` lines of `networkpolicies.yaml` and commit it (Argo CD deploys
what's committed or pushed as `lab`; `make kind-up` refuses to run while they differ).

### Check Part 6

```bash
kubectl get nodes                       # three nodes, Ready
kubectl -n kube-system get pods         # all Running
```

---

## Part 7: the services outside the cluster

These run next to kind on its Docker network, as a production cluster's secret manager, state store and backups live
outside it. Each script is idempotent, writes its keys under `~/.config/giodat/` (your user only), and is safe to rerun.
**Order matters:** OpenBao first (the others put keys into it), and the cluster before all of them (they join its
network).

```bash
cd ~/Documents/giodat
deploy/openbao/setup.sh          # the secret manager: its CA, started, initialised, unsealed
deploy/tfstate/setup.sh          # Terraform's state bucket (versioned, locked), https://127.0.0.1:8433
deploy/pgbackups/setup.sh        # Postgres's backups store, https://pgbackups:8433 (127.0.0.1:8435 here)
deploy/llm/setup.sh              # optional, with the Ollama model of Part 5: the model service behind a gateway
docker compose -f deploy/oidc/docker-compose.yml up -d    # optional: the mock IdP, for sign-in through SSO
```

`~/.config/giodat/openbao/init.json` holds this machine's OpenBao unseal key and root token. **Never copy it,
never commit it, back it up somewhere only you can read**: losing it means losing every credential the lab holds.

Every shell that runs Terraform needs the environment these wrote:

```bash
. ~/.config/giodat/openbao/env && . ~/.config/giodat/tfstate/env
[ -f ~/.config/giodat/llm/env ] && . ~/.config/giodat/llm/env     # only with the local model (sets TF_VAR_llm_backend=ollama)
```

(`make kind-up` sources them itself. You need them by hand only for `terraform` commands of your own.)

### Check Part 7

```bash
docker ps --format '{{.Names}}' | grep -E "openbao|tfstate|pgbackups|llm|oidc"
bao status 2>/dev/null || docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao status   # Sealed: false
```

---

## Part 8: the first Terraform run, in two steps

On a new cluster, some resources need others' CRDs before Terraform can even plan them: the External Secrets
Operator's (ExternalSecret, SecretStore) and cert-manager's (ClusterIssuer, Certificate). So first apply OpenBao's
plumbing and those two operators, then fill OpenBao, then everything else (Part 10).

```bash
cd ~/Documents/giodat/deploy/terraform
. ~/.config/giodat/openbao/env && . ~/.config/giodat/tfstate/env
terraform init                    # providers, checked against the committed lock file; the state goes to the bucket
terraform apply -target=kubernetes_namespace_v1.giodat \
  -target=vault_mount.giodat -target=vault_kubernetes_auth_backend_role.eso -target=vault_kubernetes_auth_backend_config.kind \
  -target=kubernetes_cluster_role_binding_v1.eso_token_review -target=kubernetes_config_map_v1.openbao_ca \
  -target=helm_release.external_secrets -target=helm_release.reloader -target=helm_release.cert_manager
cd ../.. && python3 deploy/openbao/seed.py      # a new random value for every credential the lab needs
```

`seed.py` never overwrites a value that's already there, so rerunning it is safe. It leaves one field empty on
purpose: Claude's API key (`llm`, `anthropic_api_key`). That's yours to add if you want ask answered by Claude
(`README.md` in this folder, "What answers ask").

### Check Part 8

```bash
kubectl -n giodat get pods 2>/dev/null; kubectl -n external-secrets get pods; kubectl -n cert-manager get pods   # Running
docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv list -mount=giodat      # api-auth, postgres, storage, ...
```

---

## Part 9: seed the two models the cluster can't download

The embedder's model and ClamAV's virus signatures go into the volumes their pods will use, under the names those
StatefulSets claim (they adopt existing claims):

```bash
cd ~/Documents/giodat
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
  securityContext: {runAsNonRoot: true, runAsUser: 1000, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: seed
      image: busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
      command: [sleep, "3600"]
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: models, mountPath: /models}, {name: clamav, mountPath: /clamav}]
  volumes:
    - {name: models, persistentVolumeClaim: {claimName: models-embeddings-0}}
    - {name: clamav, persistentVolumeClaim: {claimName: db-clamav-0}}
YAML
kubectl -n giodat wait --for=condition=Ready pod/seed --timeout=300s
kubectl -n giodat exec -i seed -- tar -C /models -xf - < /tmp/models.tar
kubectl -n giodat exec -i seed -- tar -C /clamav -xf - < /tmp/clamav.tar
kubectl -n giodat exec seed -- find /models /clamav -mindepth 1 -exec chmod a+rwX {} +   # the contents: their pods run as other users
kubectl -n giodat delete pod seed
rm /tmp/models.tar /tmp/clamav.tar
```

(The seed pod runs non-root because the namespace enforces Pod Security `restricted`. kind's new volumes are
world-writable, so it can write them; their top folders stay root's, so only what's inside gets the chmod.)

### Check Part 9

```bash
kubectl -n giodat get pvc models-embeddings-0 db-clamav-0      # both Bound
```

---

## Part 10: everything else, `make kind-up`

From here on this one command is the deploy, now and every time after:

```bash
cd ~/Documents/giodat
AUTO_APPROVE=1 make kind-up        # without AUTO_APPROVE, Terraform shows its plan and asks
```

What it does, in order (`deploy/terraform/kind-up.sh`):
1. builds the app's image and compose's web and adapter images;
2. starts the lab's registry and pull-through caches (`deploy/registry`) and pushes the images there;
3. points each node's containerd at those registries (`kind-registry.sh`) and makes sure kube-proxy runs in
   nftables mode;
4. cleans up: images no container uses on the nodes, old build cache, the lab's dangling images;
5. applies the caps (`kind-limits.sh`) and checks kind's network range against the network policies;
6. `terraform apply`: Traefik, OpenBao's consumers, Elasticsearch, Postgres, Kafka, Valkey, SeaweedFS, monitoring,
   logs, Argo CD;
7. `kind-deploy.sh`: commits this tree with the images' digests and pushes it as `lab`, then waits until Argo CD
   has synced that commit (`migrate` first) and every resource is healthy.

The first run downloads every third-party image once, through the caches. On a slow link that takes a long time
(budget an hour or more); later runs take a few minutes. It ends with `kind is up with this tree's code`.

### Check Part 10

```bash
kubectl -n giodat get pods                                   # all Running or Completed
kubectl -n argocd get application giodat                     # SYNC STATUS Synced, HEALTH STATUS Healthy
curl --resolve api.giodat.test:8088:127.0.0.1 \
  --cacert <(kubectl -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d) \
  https://api.giodat.test:8088/readyz                        # "status":"ok", every dependency listed
```

---

## Part 11: prove it, the stack tests

```bash
cd ~/Documents/giodat
make kind-e2e                      # API (31), web app (13) and admin consoles (6), through port-forwards; ~5 min
make kind-rollout-check            # the APIs and web apps restart under traffic: 0 failed requests
```

On a cluster that was just built, the first run can fail a few browser tests (an ask waits for the local model's
first, cold answer; storage is still settling): run `make kind-e2e` again before looking further (2026-11-18: 3
failed on the first run, all 13 passed on the second). Wait until the nodes are quiet before running the suites right after a `kind-up`
(`kubectl top nodes`: under ~60% CPU). Tests that ask the local model or wait for indexing fail on time limits while
the post-deploy restarts still use the CPU.

**Done.** The lab is set up.

---

## Daily use

**Use the app in a browser.** The web apps expect their localhost addresses (built in at image build time), so reach
them through port-forwards, as the tests do:

```bash
for f in api:8000:8000 web:3001:3001 admin-web:3000:3000 operator-web:3002:3000 seaweedfs-s3:8333:8333 files-proxy:8334:8334; do
  IFS=: read -r s l r <<IN
$f
IN
  kubectl -n giodat port-forward "svc/$s" "$l:$r" >/dev/null 2>&1 &
done
# then http://localhost:3001 (the user app, dev login), http://localhost:3000 (the tenant console) and
# http://localhost:3002 (the operator console: it reaches api-internal inside the cluster, which needs no forward);
# stop them with: kill $(jobs -p)
```

**Change code and see it running:** edit, then `AUTO_APPROVE=1 make kind-up`, then `make kind-e2e`. Uncommitted
work is deployed too (it rides in the `lab` commit); `main` isn't touched.

**The UIs** (each a port-forward): Prometheus, Alertmanager, Grafana, the alert mails (Mailpit), Argo CD, Loki's logs:
the commands are in `README.md` in this folder ("Monitoring", "GitOps", "Logs").

**After a reboot**, in this order:

```bash
docker start lab-control-plane lab-worker lab-worker2 2>/dev/null   # usually already back (restart policy)
cd ~/Documents/giodat
deploy/openbao/setup.sh            # unseals OpenBao (sealed after every restart)
deploy/tfstate/setup.sh && deploy/pgbackups/setup.sh
[ -f ~/.config/giodat/llm/env ] && deploy/llm/setup.sh
kubectl get nodes && kubectl -n giodat get pods                     # give it a few minutes to settle
```

If pods can't resolve names after the machine resumed from sleep: `docs/RUNBOOK.md` "Kind: names stop resolving
after the machine resumed" (restart the node containers).

**One stack at a time.** Before using compose: `docker stop lab-control-plane lab-worker lab-worker2`. Before using
kind again: `docker compose stop`, then `docker start lab-control-plane lab-worker lab-worker2`. Compose's Postgres
alone is fine beside kind (the tests' `TEST_DATABASE_URL`).

**Disk.** `make kind-up` cleans up after itself. `docker system df` and `df -h /` show where space goes. Elasticsearch
on kind refuses new shards below 10 GB free and blocks writes below 3 GB (its watermarks).

---

## When something goes wrong

| Symptom | What to do |
|---|---|
| `make kind-up`: "kind's network is …: update its CIDR" | Part 6, "Kind's network address" |
| `terraform plan` fails with "no matches for kind" on a new cluster | an operator's CRDs aren't there yet: Part 8's targeted apply first |
| `terraform` can't reach the state, or "permission denied" from OpenBao | run `deploy/tfstate/setup.sh` / `deploy/openbao/setup.sh` (after a reboot both are needed), then source the env files |
| "unable to create session key: disk quota exceeded" when containers start | the kernel key quota (Part 1.4); with compose and kind both up, `docker compose stop` |
| `make kind-up`: "Helm release error … context deadline exceeded" on its first run | images still downloading (`kubectl get pods -A`: ContainerCreating, events "Pulling"): wait until they're pulled, then `make kind-up` again |
| `make kind-up`: "installation failed … cannot re-use a name that is still in use" | an earlier install of that release timed out: Helm kept it, Terraform didn't. On a new cluster (nothing in it yet): `helm -n <namespace> uninstall <release>`, then `make kind-up` again |
| The backup sidecar logs "Expected empty archive" (PostgresWalArchivingFailing) | the cluster was rebuilt or restored: bump `pg_backup_generation` (variables.tf), `make kind-up` (RUNBOOK "Postgres lost") |
| `make kind-up` waits 15 minutes on Argo CD | `kubectl -n argocd get application giodat -o yaml` (`status.conditions`, `operationState.message`); RUNBOOK "Kind: Argo CD doesn't sync" |
| A Service doesn't answer while its pods are ready | kube-proxy's log; RUNBOOK (the same entry) |
| Elasticsearch yellow, a replica unassigned | RUNBOOK "Kind: Elasticsearch stays yellow" |
| `git push` of `lab` asks for a password | Part 4.2 (`credential.helper store`, the token as password) |
| Pods can't reach anything after resuming from sleep | RUNBOOK "Kind: names stop resolving after the machine resumed" |
| Tests fail on time limits (ask, versions) | wait for the nodes to settle (Part 11), then rerun |

## Taking it down

```bash
kind delete cluster --name lab                                       # the cluster and everything in it (its data too)
docker compose -f deploy/registry/docker-compose.yml down            # the registries (add -v to drop their caches)
for d in openbao tfstate pgbackups llm oidc; do docker compose -f deploy/$d/docker-compose.yml down; done
```

The OpenBao, state and backups containers' volumes stay unless you remove them with `down -v`. Remove them only if
you mean to start over: with them go every credential, Terraform's state and Postgres's backups.
