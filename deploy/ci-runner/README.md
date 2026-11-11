# The CI runner: a disposable VM, one job per boot

Pull requests run code from whoever opened them. Their jobs run here: on a separate VM that takes one job, powers off
and is reset to a clean snapshot before the next. Never on a developer's machine: until now `e2e.yml` ran on the
dev VM itself (host mode, the developer's user and Docker) and `ci.yml` in containers on the dev VM's Docker,
which was safe only while nobody else could open pull requests (`docs/DESIGN_LOG.md` 39).

**Not set up or tested yet** (the user's decision, 2026-11-11): this is how to build it. Until then the workflows'
labels have no runner, so their jobs wait.

| What | Where |
|---|---|
| The VM's image: Docker, pinned and checksum-checked act_runner / Node / uv, Chromium's libraries, the units | `cloud-init.yaml` |
| One job per boot: register (ephemeral), delete the registration token, run one job, power off | `ci-runner-register.service`, `ci-runner.service` (in `cloud-init.yaml`) |
| Reset before every job: restore the clean snapshot, boot, wait for the power-off | `runner-loop.sh` (on the VM's host) |
| The workflows' labels: `e2e-vm` (`e2e.yml`, on the VM itself), `ubuntu-latest` (`ci.yml`, in a container) | `cloud-init.yaml`, checked by `tests/unit/test_deploy_config.py` |

## Why it's safe enough

- **Nothing to steal on the VM:** no secrets in the workflows; the registration token is never in cloud-init's
  user-data and is shredded before the job starts (the job is root-equivalent there, through Docker); the runner's
  own credential is valid for this one job (`--ephemeral`). Residual: a root job could try to recover the shredded
  file's blocks from the VM's disk; rotate the token if a job ever looks hostile.
- **Nothing left behind:** every boot starts from the snapshot, so a job can't plant something for the next (a
  poisoned cache, a backdoored tool, a stolen token for later).
- **Nothing else in reach:** the VM's network reaches Gitea and the internet (images, packages), not your LAN or the
  dev VM's other services. Set that up in the hypervisor or firewall (below).

## Build the image (once, and to update the tools)

1. **The VM:** Ubuntu 24.04 cloud image (`noble-server-cloudimg-amd64.img`), 4 CPUs, 8 GB RAM, 60 GB disk (the
   stack's images and the embedding model).
**Requires** Gitea 1.23 or later and act_runner 0.2.12 or later (ephemeral runners; the image installs 0.6.1).

1. **The VM:** Ubuntu 24.04 cloud image (`noble-server-cloudimg-amd64.img`), 4 CPUs, 8 GB RAM, 60 GB disk (the
   stack's images and the embedding model).
2. **Its network:** a host-only or NAT network of its own. Gitea must be reachable from it under the URL it calls
   itself: today it listens on `127.0.0.1` of the dev VM, so bind it to that network's address too **and** set its
   `ROOT_URL` to that address (jobs check the code out from `ROOT_URL`). Firewall the VM: Gitea's port and outbound
   HTTPS only.
3. **The seed:** `cloud-init.yaml` alone as user-data, **without the token** (cloud-init keeps its user-data under
   `/var/lib/cloud`, where a job could read it):

   ```bash
   cloud-localds seed.iso cloud-init.yaml        # cloud-image-utils; attach seed.iso as a CD to the VM
   ```
4. **First boot:** cloud-init installs everything and powers the VM off. Detach `seed.iso`.
5. **Second boot, by hand** (no token yet: the runner units don't start):
   - optional, faster jobs: check out the repo as `runner`, `COMPOSE_PROJECT_NAME=giodat-ci docker compose pull` and
     `... up -d embeddings` until the model is loaded, then `... down` (volumes stay: the model is in the image);
   - `/etc/ci-runner/instance`: Gitea's URL as the VM sees it, e.g. `http://gitea.ci.internal:8080`;
   - `/etc/ci-runner/token` (root, 0600): a **repository-level** registration token (the repo's Settings > Actions >
     Runners > Create new runner), so these runners serve this repo only;
   - `sudo cloud-init clean --logs` (no copy of the seed left), then power off.
6. **Snapshot it** as `clean`. That snapshot is what every job starts from. A token you rotate in Gitea means a new
   snapshot (repeat 5 and 6).

## Run it

On the VM's host, as a service (systemd, or the hypervisor's autostart):

```bash
deploy/ci-runner/runner-loop.sh giodat-ci clean
```

Each round restores `clean`, boots the VM headless; the VM registers for one job, runs it and powers off; repeat. A
job that hangs is cut off after 2 hours (the workflow's own timeout is 45 minutes).

**Gitea settings:** require approval before running workflows from forks or first-time contributors, if your Gitea
version offers it; keep secrets out of `pull_request` workflows (both are free of them today).

## Retire the dev VM's runners (once this one works)

Both still exist on the dev VM, but no workflow asks for their labels any more (`vm-host` is gone; `ubuntu-latest` is
served here). To remove them for good:

```bash
systemctl --user disable --now act-runner-host     # the host-mode runner (~/gitea/host-runner)
# and the `runner` service in ~/gitea/docker-compose.yml (the containerized one); then delete both in Gitea's
# Settings > Actions > Runners
```
