#!/bin/sh
# Deploys the app's images tagged TAG in the lab's registry (deploy/registry) the GitOps way (DESIGN_LOG 58): this
# tree (committed or not) with the overlay's images pinned to those images' digests, as a write-back commit on top of
# HEAD, force-pushed (with lease) as Gitea's `lab`; then waits until Argo CD has synced that commit and the app is
# healthy, and deletes the builds nothing is tagged with any more. make kind-up (TAG dev), make kind-upgrade-drill.
#   deploy/terraform/kind-deploy.sh TAG [what the images are, for the commit message]
set -eu
tag=${1:?usage: kind-deploy.sh TAG [what]}
what=${2:-$tag}
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
overlay=deploy/k8s/overlays/kind/kustomization.yaml
cp "$overlay" "$tmp/overlay"
for i in giodat giodat-web giodat-admin-web giodat-adapter; do
  digest=$(curl -sfI -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
    "http://localhost:5001/v2/$i/manifests/$tag" | tr -d '\r' | awk 'tolower($1) == "docker-content-digest:" {print $2}')
  [ -n "$digest" ] || { echo "no $i:$tag in the lab registry" >&2; exit 1; }
  sed -i "s|- {name: $i, newName: localhost:5001/$i}|- {name: $i, newName: localhost:5001/$i, digest: $digest}|" "$tmp/overlay"
done
grep -c "digest: sha256:" "$tmp/overlay" | grep -qx 4 || { echo "the overlay's images didn't all get a digest" >&2; exit 1; }
# the write-back commit, built in a temporary index: the working tree, the index and the branch are untouched
# (.gitignore'd files stay out; untracked ones go in, listed here)
untracked=$(git ls-files --others --exclude-standard)
[ -z "$untracked" ] || printf 'pushed to lab, not yet committed:\n%s\n' "$untracked"
commit=$(
  export GIT_INDEX_FILE="$tmp/index"
  git read-tree HEAD && git add -A
  git update-index --cacheinfo "100644,$(git hash-object -w "$tmp/overlay"),$overlay"
  dirty=$(git diff --cached --quiet HEAD -- . ":!$overlay" || echo " + uncommitted changes")
  git commit-tree "$(git write-tree)" -p HEAD -m "lab: $(git rev-parse --short HEAD)$dirty, images $what by digest"
)
# Gitea on kind's network, so Argo CD reads it as http://gitea:8080 (it listens on 127.0.0.1 only towards this machine)
docker network inspect kind -f '{{range .Containers}}{{.Name}} {{end}}' | grep -qw gitea-server-1 \
  || docker network connect --alias gitea kind gitea-server-1
git push -q --force-with-lease origin "$commit:refs/heads/lab"   # `lab` only (the user's standing OK); main never
# Argo CD: auto-sync back on if someone paused it by hand (RUNBOOK: Terraform doesn't see that change), look at `lab`
# now (it polls every 3 minutes), then wait for that commit synced (its hooks too: migrate first) and every resource
# healthy (Deployments rolled out: new digests, new pods)
argo_kubectl() { kubectl --context kind-lab -n argocd "$@"; }
argo_kubectl patch application giodat --type=merge -p '{"spec":{"syncPolicy":{"automated":{"prune":true,"selfHeal":true}}}}' \
  >/dev/null
argo_kubectl annotate application giodat argocd.argoproj.io/refresh=normal --overwrite >/dev/null
want="$commit Succeeded Synced Healthy"
i=0; until [ "$(argo_kubectl get application giodat -o jsonpath='{.status.operationState.syncResult.revision} {.status.operationState.phase} {.status.sync.status} {.status.health.status}')" = "$want" ]; do
  case "$(argo_kubectl get application giodat -o jsonpath='{.status.operationState.syncResult.revision} {.status.operationState.phase}')" in
    "$commit Failed" | "$commit Error")   # a hook (migrate) or an apply failed: no use waiting
      echo "Argo CD's sync of $commit failed: $(argo_kubectl get application giodat -o jsonpath='{.status.operationState.message}')" >&2
      exit 1 ;;
  esac
  i=$((i + 1)); [ "$i" -lt 180 ] || { echo "Argo CD didn't sync $commit healthy in 15 minutes: kubectl -n argocd get application giodat -o yaml" >&2; exit 1; }
  sleep 5
done
# now that the cluster runs these digests, the builds no tag points at go (each is new layers: the disk). A failed sync
# exited above, so the running release keeps its images. shortcut: collected while the registry runs, safe while one
# user pushes; with a second pusher (CI), stop the registry for it or use one with online collection
docker exec giodat-registry-kind-registry-1 registry garbage-collect --delete-untagged /etc/distribution/config.yml \
  >/dev/null 2>&1 || echo "the registry's cleanup failed: its disk keeps the old builds" >&2
echo "deployed: lab = $(git rev-parse --short "$commit") (images $what)"
