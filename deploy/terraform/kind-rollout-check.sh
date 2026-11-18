#!/bin/sh
# `make kind-rollout-check` (STATUS: kind closer to production, e): the APIs and web apps restart one after another
# while requests keep arriving through the ingress, as users' do; it passes only if every rollout finished and no
# request failed. Covers the routed apps (api, web, admin-web: GET /readyz and /login, 200 only); api-internal and
# operator-web have no route and roll with the same settings (replicas 2, maxUnavailable 0, preStop, a grace period
# longer than the slowest request: base/api.yaml).
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
k() { kubectl --context kind-lab -n giodat "$@"; }
stop=$(mktemp)
ca=$(mktemp)
load=""
cleanup() { echo stop > "$stop"; [ -z "$load" ] || wait "$load" 2>/dev/null; rm -f "$stop" "$ca"; }
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
# HTTPS at the edge (STATUS: d): the lab CA cert-manager signed the Ingress's certificate with
kubectl --context kind-lab -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > "$ca" \
  || exit 1
uv run python - "$stop" "$ca" <<'PY' &
import socket, sys, threading, time
import requests
_resolve = socket.getaddrinfo
def resolve(host, *a, **kw):   # *.giodat.test is this machine's kind (no /etc/hosts entry needed); SNI keeps the name
    return _resolve("127.0.0.1" if str(host).endswith(".giodat.test") else host, *a, **kw)
socket.getaddrinfo = resolve
results = {"ok": 0, "failed": 0, "errors": {}}
targets = [("api.giodat.test", "/readyz"), ("app.giodat.test", "/login"), ("admin.giodat.test", "/login")]
def worker(host, path):
    s = requests.Session()
    while not open(sys.argv[1]).read().startswith("stop"):
        try:
            r = s.get(f"https://{host}:8088{path}", verify=sys.argv[2], timeout=10, allow_redirects=False)
            ok, key = r.status_code == 200, f"{host} {r.status_code}"
        except Exception as e:
            ok, key = False, f"{host} {type(e).__name__}"
        results["ok" if ok else "failed"] += 1
        if not ok:
            results["errors"][key] = results["errors"].get(key, 0) + 1
        time.sleep(0.05)
threads = [threading.Thread(target=worker, args=t) for t in targets for _ in range(2)]
for t in threads: t.start()
for t in threads: t.join()
print(f"requests: {results['ok']} answered, {results['failed']} failed {results['errors']}")
sys.exit(1 if results["failed"] or not results["ok"] else 0)
PY
load=$!
sleep 5
rolled=0
for d in api api-internal web admin-web operator-web; do
  k rollout restart "deploy/$d" >/dev/null && k rollout status "deploy/$d" --timeout=600s >/dev/null \
    || { echo "$d didn't roll out" >&2; rolled=1; }
done
sleep 5
echo stop > "$stop"
wait "$load"; rc=$?
load=""
[ "$rc" -eq 0 ] && [ "$rolled" -eq 0 ]
