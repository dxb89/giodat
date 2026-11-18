#!/bin/sh
# `make kind-load-probe`: compose's overload probe (tests/e2e/load_probe.py: search and ask far past the per-user
# limits; every answer 200, 429 or 503, fast rejections, nothing past its budget, recovered afterwards) against the
# kind lab THROUGH THE EDGE, as users reach it: HTTPS via Traefik to both API replicas, the lab CA verified. (`make
# kind-e2e ARGS=load-probe` goes through a port-forward instead: one pod, no edge.) Storage stays a port-forward: the
# presigned upload URLs name localhost:8333. ~3 min. Exit 0 held, 1 broken, 2 inconclusive.
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
k() { kubectl --context kind-lab -n giodat "$@"; }
tmp=$(mktemp -d)
pid=""
trap 'kill $pid 2>/dev/null; rm -rf "$tmp"' EXIT
trap 'exit 130' INT TERM HUP
kubectl --context kind-lab -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d \
  > "$tmp/ca" || exit 1
k port-forward svc/seaweedfs-s3 8333:8333 >/dev/null 2>&1 & pid=$!
i=0; until curl -s -o /dev/null localhost:8333; do   # the setup's uploads go there: wait for the forward
  i=$((i + 1)); [ "$i" -lt 30 ] || { echo "storage's port-forward didn't come up" >&2; exit 1; }; sleep 1
done
. ~/.config/giodat/openbao/env
E2E_JWT_SECRET=$(docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth) \
  || exit 1
LLM_TIMEOUT_S=$(k exec deploy/api -- printenv LLM_TIMEOUT_S 2>/dev/null || echo 30)
export E2E_JWT_SECRET LLM_TIMEOUT_S
export E2E_API_URL=https://api.giodat.test:8088 REQUESTS_CA_BUNDLE="$tmp/ca" PYTHONPATH=tests/e2e:tests:.
# *.giodat.test is this machine's kind: resolved here (no /etc/hosts entry), the name kept for TLS (SNI)
uv run python -c '
import runpy, socket
_resolve = socket.getaddrinfo
def resolve(host, port, *a, **kw):
    return _resolve("127.0.0.1" if isinstance(host, str) and host.endswith(".giodat.test") else host, port, *a, **kw)
socket.getaddrinfo = resolve
runpy.run_path("tests/e2e/load_probe.py", run_name="__main__")'
