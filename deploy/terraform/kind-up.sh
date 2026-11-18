#!/bin/sh
# The kind lab as the dev stack (`make kind-up`): build the images, push them to the lab's registry (deploy/registry),
# clean the nodes, cap their resources, apply the rest (Terraform), then deploy the app: this tree pushed to Gitea's
# `lab` branch with the images' digests, synced by Argo CD (kind-deploy.sh).
# Needs OpenBao unsealed and the outside stores up (README "On another computer"); compose stopped (the kernel's key
# quota can't hold both). Terraform asks before applying; AUTO_APPROVE=1 doesn't.
set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
. ~/.config/giodat/openbao/env
. ~/.config/giodat/tfstate/env
[ -f ~/.config/giodat/llm/env ] && . ~/.config/giodat/llm/env   # llm_backend=ollama, if deploy/llm is set up
# the images: the app's, and compose's builds of the web apps (their NEXT_PUBLIC_* are build args) and the adapter
docker build -q --label com.docker.compose.project=giodat-dev -t giodat:dev . >/dev/null
docker compose build -q web admin-web s3-event-adapter
docker tag giodat-dev-web:latest giodat-web:dev
docker tag giodat-dev-admin-web:latest giodat-admin-web:dev
docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
# pushed to the lab's registry (deploy/registry), which the nodes pull from (the overlay's images, kind-registry.sh)
docker compose -f deploy/registry/docker-compose.yml up -d --quiet-pull
for i in giodat giodat-web giodat-admin-web giodat-adapter; do
  docker tag "$i:dev" "localhost:5001/$i:dev" && docker push -q "localhost:5001/$i:dev" >/dev/null
done
deploy/terraform/kind-registry.sh   # the nodes' containerd: the lab registries as mirrors (idempotent)
# kube-proxy in nftables mode, as kind.yaml makes new clusters (a cluster made before 2026-11-18 is switched here once):
# iptables-nft's syncs fail in rootless Docker once the rules outgrow a 208 KiB buffer it can't enlarge
kp() { kubectl --context kind-lab -n kube-system "$@"; }
if ! kp get configmap kube-proxy -o jsonpath='{.data.config\.conf}' | grep -qx 'mode: nftables'; then
  kp get configmap kube-proxy -o json | sed 's/\\nmode: iptables\\n/\\nmode: nftables\\n/' | kp replace -f - >/dev/null
  kp get configmap kube-proxy -o jsonpath='{.data.config\.conf}' | grep -qx 'mode: nftables' \
    || { echo "kube-proxy's mode didn't change" >&2; exit 1; }
  kp rollout restart ds/kube-proxy >/dev/null && kp rollout status ds/kube-proxy --timeout=300s >/dev/null
fi
# each node keeps every image it replaced (README step 2): drop those no current image shares, and the build cache
for n in $(kind get nodes --name lab); do docker exec -i "$n" sh -s <<'SH'
ctr -n k8s.io images ls | awk 'NR>1 {print $1, $3}' > /root/imgs
awk '$1 !~ /^(docker\.io\/library\/)?import-/ {print $2}' /root/imgs | sort -u > /root/kept
awk '$1 ~ /^(docker\.io\/library\/)?import-/ {print $2, $1}' /root/imgs | sort | join -v1 - /root/kept \
  | awk '{print $2}' | xargs -r ctr -n k8s.io images rm --sync > /dev/null
SH
done
# Docker's leftovers from every rebuild (Docker 29 dropped the keep-storage flag: the cache grew to 30 GB): build
# cache unused for two days (the package download caches the builds use each time stay: the slow link), and the
# replaced images of the lab's own compose projects (this one's, the upgrade drill's), nothing else on this machine
docker builder prune -f --filter until=48h >/dev/null
for p in giodat-dev giodat-previous; do
  docker images --filter dangling=true --filter "label=com.docker.compose.project=$p" -q
done | sort -u | xargs -r docker rmi >/dev/null 2>&1 || true   # one still used by a container stays
deploy/terraform/kind-limits.sh   # 26 GB and 5 CPUs at most, so the host stays responsive (idempotent)
# the network policies name kind's Docker network (the model service and the IdP outside the cluster): Docker
# assigns it, so check it still is what they say
subnet=$(docker network inspect kind -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | tr ' ' '\n' | grep -m1 '\.')
grep -q "cidr: $subnet}" deploy/k8s/overlays/kind/networkpolicies.yaml \
  || { echo "kind's network is $subnet: update its CIDR in deploy/k8s/overlays/kind/networkpolicies.yaml" >&2; exit 1; }
cd deploy/terraform
if [ "${AUTO_APPROVE:-}" = 1 ]; then terraform apply -auto-approve; else terraform apply; fi
cd "$root"
deploy/terraform/kind-deploy.sh dev "this tree's"   # the app: pushed as `lab`, synced by Argo CD, healthy
echo "kind is up with this tree's code"
