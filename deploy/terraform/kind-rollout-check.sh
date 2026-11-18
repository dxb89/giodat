#!/bin/sh
# `make kind-rollout-check` (STATUS: kind closer to production, e): the APIs and web apps restart one after another
# while requests keep arriving through the ingress, as users' do; it passes only if every rollout finished and no
# request failed. Covers the routed apps (api, web, admin-web: GET /healthz and /login, 200 only:
# kind-traffic.py); api-internal and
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
uv run python deploy/terraform/kind-traffic.py "$stop" "$ca" &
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
