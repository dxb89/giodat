#!/bin/sh
# `make load-ingest` on kind (`make kind-load-ingest`; STATUS "Load tests"): a backlog past STUCK_AFTER_S x
# MAX_STAGE_ATTEMPTS ends with every file ready. The reconciler's thresholds scaled down for the run, from the same file
# compose uses (docker-compose.load.yml: one owner for the numbers), put into app-config (Reloader rolls the app), and
# the original app-config back however the run ends. Prometheus (kind's, monitoring.tf) proves what the reconciler did.
# ~20 minutes; not a test (exit 0 held, 1 broken, 2 inconclusive).
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
k() { kubectl --context kind-lab -n giodat "$@"; }
tmp=$(mktemp -d)
pids=""
# the original, before anything changes: without it there is nothing to restore, so nothing is touched
k get configmap app-config -o json > "$tmp/app-config.json" || { rm -rf "$tmp"; exit 1; }
# app-config is Argo CD's (argocd.tf): its self-heal would undo the run's settings, so auto-sync pauses for the run
argo_kubectl() { kubectl --context kind-lab -n argocd "$@"; }
argo_kubectl get application giodat -o jsonpath='{.spec.syncPolicy.automated}' > "$tmp/automated" || { rm -rf "$tmp"; exit 1; }
# Reloader rolls the app when app-config changes: wait until the running API has the wanted STUCK_AFTER_S, then for
# every rollout to finish
settle() {
  i=0; until [ "$(k exec deploy/api -- printenv STUCK_AFTER_S 2>/dev/null)" = "$1" ]; do
    i=$((i+1)); [ $i -lt 90 ] || { echo "the app never got STUCK_AFTER_S=$1" >&2; return 1; }; sleep 5; done
  for d in $(k get deploy -o name | grep -E "/(api|api-internal|worker-.*)$"); do
    k rollout status "$d" --timeout=900s >/dev/null || echo "$d didn't roll out" >&2; done
}
restore() {
  kill $pids 2>/dev/null
  # back to exactly what it was: the settings that had values get them again, the ones it didn't have go
  uv run python - "$tmp/app-config.json" <<'PY' | k patch configmap app-config --type=json -p "$(cat)" >/dev/null
import json, sys
import yaml
orig = json.load(open(sys.argv[1]))["data"]
load = yaml.safe_load(open("docker-compose.load.yml"))["x-load"]
print(json.dumps([{"op": "replace", "path": f"/data/{k}", "value": orig[k]} if k in orig
                  else {"op": "remove", "path": f"/data/{k}"} for k in load]))
PY
  settle "$(uv run python -c 'import json,sys; print(json.load(open(sys.argv[1]))["data"].get("STUCK_AFTER_S", ""))' \
    "$tmp/app-config.json")"
  [ ! -s "$tmp/automated" ] || argo_kubectl patch application giodat --type=merge \
    -p "{\"spec\":{\"syncPolicy\":{\"automated\":$(cat "$tmp/automated")}}}" >/dev/null
  echo "app-config is back, Argo CD's auto-sync too"
  rm -rf "$tmp"
}
trap restore EXIT
trap 'exit 130' INT TERM HUP
[ ! -s "$tmp/automated" ] || argo_kubectl patch application giodat --type=json \
  -p '[{"op": "remove", "path": "/spec/syncPolicy/automated"}]' >/dev/null || exit 1   # already paused: nothing to do
uv run python - <<'PY' | k patch configmap app-config --type=merge -p "$(cat)" >/dev/null
import json
import yaml
print(json.dumps({"data": yaml.safe_load(open("docker-compose.load.yml"))["x-load"]}))
PY
settle "$(uv run python -c 'import yaml; print(yaml.safe_load(open("docker-compose.load.yml"))["x-load"]["STUCK_AFTER_S"])')" \
  || exit 1
for f in svc/api:8000:8000 svc/seaweedfs-s3:8333:8333 svc/files-proxy:8334:8334; do
  IFS=: read -r s l r <<IN
$f
IN
  kubectl --context kind-lab -n giodat port-forward "$s" "$l:$r" >/dev/null 2>&1 & pids="$pids $!"
done
kubectl --context kind-lab -n monitoring port-forward svc/kps-prometheus 9090:9090 >/dev/null 2>&1 & pids="$pids $!"
i=0; until curl -s -m 3 localhost:8000/readyz | grep -q '"status":"ok"'; do
  i=$((i+1)); [ $i -lt 30 ] || { echo "the API isn't ready through the forward" >&2; exit 1; }; sleep 2; done
. ~/.config/giodat/openbao/env
E2E_JWT_SECRET=$(docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth)
export E2E_JWT_SECRET
E2E_API_URL=http://localhost:8000 PYTHONPATH=tests/e2e:tests:. uv run python tests/e2e/load_ingest.py
