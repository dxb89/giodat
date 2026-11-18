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
shim='
import socket
_resolve = socket.getaddrinfo
def resolve(host, port, *a, **kw):
    return _resolve("127.0.0.1" if isinstance(host, str) and host.endswith(".giodat.test") else host, port, *a, **kw)
socket.getaddrinfo = resolve
'
uv run python -c "$shim
import runpy
runpy.run_path('tests/e2e/load_probe.py', run_name='__main__')"
rc=$?
# the edge's own limit (overlays/kind/edge-middlewares.yaml): /healthz, which the app never limits, far past one
# address's burst: Traefik must answer the overflow itself with 429 (its plain-text body, not the app's JSON), and
# nothing else may fail
sleep 10   # past the probe's traffic: this address's bucket refills
uv run python -c "$shim
import sys, threading, requests
from concurrent.futures import ThreadPoolExecutor
local = threading.local()
def one(_):
    s = getattr(local, 's', None) or setattr(local, 's', requests.Session()) or local.s
    try:
        r = s.get('https://api.giodat.test:8088/healthz', timeout=10)
        return 'edge-429' if r.status_code == 429 and not r.text.startswith('{') else str(r.status_code)
    except requests.RequestException as e:
        return type(e).__name__
with ThreadPoolExecutor(100) as pool:
    got = list(pool.map(one, range(1200)))
counts = {o: got.count(o) for o in set(got)}
print(f'edge: 1200 x /healthz over 100 connections -> {counts}')
sys.exit(0 if counts.get('edge-429') and set(counts) <= {'200', 'edge-429'} else 1)" || { echo "BROKEN: the edge didn't limit" >&2; rc=1; }
exit "$rc"
