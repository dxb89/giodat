# 58. GitOps on kind: Argo CD deploys the `lab` branch

- Date: 2026-11-18
- Status: Accepted

Kind was deployed by Terraform applying the overlay from the working tree, with `:dev` images rolled by a restart:
what ran was never a commit, and nothing reverted a manual change. The user's choices:
- **Argo CD reads Gitea's `lab` branch** (`argocd.tf`), the lab's Git server, as production deploys from its Git.
  `main` stays the user's: `make kind-up` may push `lab` only (a standing OK), never `main`.
- **A write-back commit by digest:** `kind-up` pushes the images, then commits this tree (committed or not, built in a
  temporary index: the working tree, the index and the branch stay as they are) on top of HEAD, with the overlay's
  images pinned to the pushed digests, and force-pushes it as `lab` (with lease). What runs is always a commit, the
  images exactly the ones built; a new digest rolls the pods, so no restart step. It's the shape of Argo CD Image
  Updater's write-back, without another controller. Verifying on kind before committing (CLAUDE.md) still works:
  uncommitted work rides in the `lab` commit.
- **Argo CD owns the app's manifests, auto-sync with prune and self-heal:** a kubectl change to them is reverted (the
  load-ingest check pauses auto-sync for its run). Terraform keeps the operators, the Secrets and the ConfigMaps it
  computes, the outside services and Argo CD; it forgot the app's resources (`removed`, not destroyed) for Argo to
  adopt. Argo's project allows the two namespaces the overlay renders (`giodat`, `monitoring`) and its eleven kinds,
  nothing cluster-wide: a commit to `lab` can't grant itself cluster roles.
- **The setup Jobs are hooks:** with a ttl, a plain Job would be recreated by auto-sync for ever. `db-login` and
  `migrate` run PreSync (migrations before the new pods, invariant 16: a failed migration stops the rollout);
  `init-buckets` and `init-es` during the sync, once what they need is up.
- **Found on the way: kube-proxy in nftables mode.** With Argo's Services the NAT rules passed ~300 and every
  kube-proxy sync failed ("Message too long"): iptables-nft enlarges its netlink buffer only with SO_SNDBUFFORCE,
  which rootless Docker refuses, and stays at the 208 KiB default (`net.core.wmem_default` can be set only on the
  host). New Services silently got no routes. `nft` falls back to SO_SNDBUF (up to `wmem_max`) and updates
  incrementally: kind.yaml sets `kubeProxyMode: nftables`, `kind-up` switches an older cluster. Traefik publishes
  127.0.0.1 in the Ingress's status (Argo counts an Ingress without an address as never ready).
- **Known limits, kept:** the overlay needs kustomize's `LoadRestrictionsNone` (it reads repo files outside its
  folder), which also lets a `lab` commit read files on Argo's repo server (its TLS key) into a ConfigMap: fine while
  only the user pushes `lab`; the fix is the overlay's files under `deploy/k8s/` and no flag. And `kind-up` pushes
  untracked files not in `.gitignore` too (it lists them): a stray file with a secret would reach Gitea.
