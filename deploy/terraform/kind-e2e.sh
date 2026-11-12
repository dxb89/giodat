#!/bin/sh
# The stack tests against the kind lab (`make kind-e2e`): compose's ports forwarded to the cluster's services (the web
# apps' origins are baked in as localhost), the dev JWT key from OpenBao; the forwards stop however the run ends.
# Arguments: other make targets to run the same way instead (search-eval, load-probe).
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
pids=""
trap 'kill $pids 2>/dev/null' EXIT INT TERM
# a forward is bound to one pod: if a rollout (Reloader's, after a config change) replaces it, the forward dies
for d in api api-internal web admin-web operator-web; do
  kubectl --context kind-lab -n giodat rollout status "deploy/$d" --timeout=600s >/dev/null || exit 1
done
for f in api:8000:8000 api-internal:8001:8000 admin-web:3000:3000 web:3001:3001 operator-web:3002:3000 \
         seaweedfs-s3:8333:8333 files-proxy:8334:8334; do   # storage from seaweedfs-s3: `seaweedfs` is only a DNS name
  IFS=: read -r s l r <<IN
$f
IN
  kubectl --context kind-lab -n giodat port-forward "svc/$s" "$l:$r" >/dev/null 2>&1 & pids="$pids $!"
done
i=0; until curl -s -m 3 localhost:8000/readyz | grep -q '"status":"ok"'; do
  i=$((i+1)); [ $i -lt 30 ] || { echo "the API isn't ready through the forward" >&2; exit 1; }; sleep 2; done
. ~/.config/giodat/openbao/env
E2E_JWT_SECRET=$(docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth)
export E2E_JWT_SECRET
# load-probe needs the APIs' own LLM budget (compose's comes from `docker compose exec`)
LLM_TIMEOUT_S=$(kubectl --context kind-lab -n giodat exec deploy/api -- printenv LLM_TIMEOUT_S 2>/dev/null || echo 30)
export LLM_TIMEOUT_S
status=0
for t in ${*:-e2e web-e2e admin-e2e}; do make "$t" || status=1; done
exit $status
