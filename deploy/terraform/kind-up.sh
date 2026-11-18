#!/bin/sh
# The kind lab as the dev stack (`make kind-up`): build the images, push them to the lab's registry (deploy/registry),
# push this tree to Gitea's `lab` branch with their digests (Argo CD deploys it: argocd.tf), clean the nodes, cap their
# resources, apply the rest (Terraform), wait until Argo CD has synced that commit and the app is healthy.
# Needs OpenBao unsealed and the outside stores up (README "On another computer"); compose stopped (the kernel's key
# quota can't hold both). Terraform asks before applying; AUTO_APPROVE=1 doesn't.
set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
. ~/.config/giodat/openbao/env
. ~/.config/giodat/tfstate/env
[ -f ~/.config/giodat/llm/env ] && . ~/.config/giodat/llm/env   # llm_backend=ollama, if deploy/llm is set up
# the images: the app's, and compose's builds of the web apps (their NEXT_PUBLIC_* are build args) and the adapter
docker build -q -t giodat:dev . >/dev/null
docker compose build -q web admin-web s3-event-adapter
docker tag giodat-dev-web:latest giodat-web:dev
docker tag giodat-dev-admin-web:latest giodat-admin-web:dev
docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
# pushed to the lab's registry (deploy/registry), which the nodes pull from (the overlay's images, kind-registry.sh)
docker compose -f deploy/registry/docker-compose.yml up -d --quiet-pull
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
overlay=deploy/k8s/overlays/kind/kustomization.yaml
cp "$overlay" "$tmp/overlay"
for i in giodat giodat-web giodat-admin-web giodat-adapter; do
  docker tag "$i:dev" "localhost:5001/$i:dev"
  digest=$(docker push "localhost:5001/$i:dev" | awk '/digest: sha256:/ {print $3}')
  [ -n "$digest" ] || { echo "no digest for $i" >&2; exit 1; }
  sed -i "s|- {name: $i, newName: localhost:5001/$i}|- {name: $i, newName: localhost:5001/$i, digest: $digest}|" "$tmp/overlay"
done
grep -c "digest: sha256:" "$tmp/overlay" | grep -qx 4 || { echo "the overlay's images didn't all get a digest" >&2; exit 1; }
# the write-back commit (DESIGN_LOG: GitOps on kind): this tree as it is (committed or not; .gitignore'd files stay out)
# with the digests, on top of HEAD, built in a temporary index: the working tree, the index and the branch are untouched
untracked=$(git ls-files --others --exclude-standard)
[ -z "$untracked" ] || printf 'pushed to lab, not yet committed:\n%s\n' "$untracked"
commit=$(
  export GIT_INDEX_FILE="$tmp/index"
  git read-tree HEAD && git add -A
  git update-index --cacheinfo "100644,$(git hash-object -w "$tmp/overlay"),$overlay"
  dirty=$(git diff --cached --quiet HEAD -- . ":!$overlay" || echo " + uncommitted changes")
  git commit-tree "$(git write-tree)" -p HEAD -m "lab: $(git rev-parse --short HEAD)$dirty, images by digest"
)
# Gitea on kind's network, so Argo CD reads it as http://gitea:8080 (it listens on 127.0.0.1 only towards this machine)
docker network inspect kind -f '{{range .Containers}}{{.Name}} {{end}}' | grep -qw gitea-server-1 \
  || docker network connect --alias gitea kind gitea-server-1
git push -q --force-with-lease origin "$commit:refs/heads/lab"   # `lab` only (the user's standing OK); main never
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
docker builder prune -f --keep-storage 10GB >/dev/null
deploy/terraform/kind-limits.sh   # 26 GB and 5 CPUs at most, so the host stays responsive (idempotent)
# the network policies name kind's Docker network (the model service and the IdP outside the cluster): Docker
# assigns it, so check it still is what they say
subnet=$(docker network inspect kind -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | tr ' ' '\n' | grep -m1 '\.')
grep -q "cidr: $subnet}" deploy/k8s/overlays/kind/networkpolicies.yaml \
  || { echo "kind's network is $subnet: update its CIDR in deploy/k8s/overlays/kind/networkpolicies.yaml" >&2; exit 1; }
cd deploy/terraform
if [ "${AUTO_APPROVE:-}" = 1 ]; then terraform apply -auto-approve; else terraform apply; fi
# Argo CD: look at `lab` now (it polls every 3 minutes), then wait for that commit synced (its hooks too: migrate
# first) and every resource healthy (Deployments rolled out: new digests, new pods)
a() { kubectl --context kind-lab -n argocd "$@"; }
# auto-sync back on if someone paused it by hand (RUNBOOK): Terraform doesn't see that change (argocd.tf's values)
a patch application giodat --type=merge -p '{"spec":{"syncPolicy":{"automated":{"prune":true,"selfHeal":true}}}}' \
  >/dev/null
a annotate application giodat argocd.argoproj.io/refresh=normal --overwrite >/dev/null
want="$commit Succeeded Synced Healthy"
i=0; until [ "$(a get application giodat -o jsonpath='{.status.operationState.syncResult.revision} {.status.operationState.phase} {.status.sync.status} {.status.health.status}')" = "$want" ]; do
  case "$(a get application giodat -o jsonpath='{.status.operationState.syncResult.revision} {.status.operationState.phase}')" in
    "$commit Failed" | "$commit Error")   # a hook (migrate) or an apply failed: no use waiting
      echo "Argo CD's sync of $commit failed: $(a get application giodat -o jsonpath='{.status.operationState.message}')" >&2
      exit 1 ;;
  esac
  i=$((i + 1)); [ "$i" -lt 180 ] || { echo "Argo CD didn't sync $commit healthy in 15 minutes: kubectl -n argocd get application giodat -o yaml" >&2; exit 1; }
  sleep 5
done
# now that the cluster runs the new digests, the builds they replaced go (each is new layers: the disk). A failed sync
# returned above, so the running release keeps its images. shortcut: collected while the registry runs, safe while one
# user pushes; with a second pusher (CI), stop the registry for it or use one with online collection. A tagged image
# (an upgrade drill's previous release) stays
docker exec giodat-registry-kind-registry-1 registry garbage-collect --delete-untagged /etc/distribution/config.yml \
  >/dev/null
echo "kind is up with this tree's code (lab = $(git rev-parse --short "$commit"))"
