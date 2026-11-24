#!/bin/sh
# The stack tests against the kind lab (`make kind-e2e`): compose's ports forwarded to the cluster's services (the web
# apps' origins are baked in as localhost), the dev JWT key from OpenBao; the forwards start only once every Deployment
# has stayed rolled out for KIND_SETTLE_S (90 s) and stop however the run ends.
# Arguments: other make targets to run the same way instead (search-eval, load-probe).
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
. deploy/terraform/kind-lib.sh
trap kind_stop_forwards EXIT
trap 'exit 130' INT TERM HUP
# a forward is bound to one pod: if a rollout (Reloader's, after a config change) replaces it, the forward dies
for d in api api-internal web admin-web operator-web; do
  k rollout status "deploy/$d" --timeout=600s >/dev/null || exit 1
done
# ...and a second rollout right after the first (Reloader, after a refreshed Secret) would kill the forwards mid-run
# (STATUS 2026-11-24): wait until every Deployment has stayed rolled out for a while
kind_settled || exit 1
for f in api:8000:8000 api-internal:8001:8000 admin-web:3000:3000 web:3001:3001 operator-web:3002:3000 \
         seaweedfs-s3:8333:8333 files-proxy:8334:8334; do   # storage from seaweedfs-s3: `seaweedfs` is only a DNS name
  IFS=: read -r s l r <<IN
$f
IN
  kind_forward giodat "$s" "$l" "$r"
done
kind_api_ready || exit 1
E2E_JWT_SECRET=$(kind_jwt_secret) || exit 1
LLM_TIMEOUT_S=$(kind_llm_timeout)
export E2E_JWT_SECRET LLM_TIMEOUT_S
kind_warm_model
status=0
for t in ${*:-e2e web-e2e admin-e2e}; do make "$t" || status=1; done
exit $status
