#!/bin/sh
# `make kind-rollout-check` (STATUS: kind closer to production, e): the APIs and web apps restart one after another
# while requests keep arriving through the ingress, as users' do; it passes with no request failed. (api-internal and
# operator-web have no route: the same settings cover them.)
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
k() { kubectl --context kind-lab -n giodat "$@"; }
out=$(mktemp)
uv run python - "$out" <<'PY' &
import sys, threading, time
import requests
stop, results = time.time() + 100000, {"ok": 0, "failed": 0, "errors": {}}
targets = [("api.giodat.test", "/readyz"), ("app.giodat.test", "/login"), ("admin.giodat.test", "/login")]
def worker(host, path):
    s = requests.Session()
    while not open(sys.argv[1]).read().startswith("stop"):
        try:
            r = s.get("http://127.0.0.1:8088" + path, headers={"Host": host}, timeout=10, allow_redirects=False)
            ok = r.status_code in (200, 307, 308)
            key = f"{host} {r.status_code}"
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
for d in api api-internal web admin-web operator-web; do
  k rollout restart "deploy/$d" >/dev/null && k rollout status "deploy/$d" --timeout=600s >/dev/null || echo "$d didn't roll out" >&2
done
sleep 5
echo stop > "$out"
wait $load; rc=$?
rm -f "$out"
exit $rc
