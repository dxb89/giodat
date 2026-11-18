#!/bin/sh
# `make oidc-refresh-check` on kind (`make kind-oidc-refresh-check`): two web pods behind a balancer keep an SSO user
# signed in across token rotations, with one refresh request per rotation at the IdP (their refreshes shared through
# Valkey, DESIGN_LOG 38). Needs kind on SSO (TF_VAR_sso=true, deploy/oidc up). The web app runs two pods (base:
# replicas 2); a throwaway balancer in front for the run, removed and the replica count restored however it ends.
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
k() { kubectl --context kind-lab -n giodat "$@"; }
[ -n "$(k get configmap auth-web -o jsonpath='{.data.OIDC_ISSUER}' 2>/dev/null)" ] \
  || { echo "kind isn't on SSO: TF_VAR_sso=true terraform apply first (deploy/oidc up)" >&2; exit 2; }
pid=""
replicas=$(k get deploy/web -o jsonpath='{.spec.replicas}') || exit 1
restore() {
  kill $pid 2>/dev/null
  k delete -f tests/e2e/oidc_refresh/kind-lb.yaml --ignore-not-found >/dev/null
  k scale deploy/web --replicas="$replicas" >/dev/null
  echo "kind's web app is back to $replicas pods, the balancer gone"
}
trap restore EXIT
trap 'exit 130' INT TERM HUP
[ "$replicas" -ge 2 ] || k scale deploy/web --replicas=2 >/dev/null   # two instances, as the check needs
k rollout status deploy/web --timeout=600s >/dev/null || exit 1
k apply -f tests/e2e/oidc_refresh/kind-lb.yaml >/dev/null   # after both pods: nginx resolves them at start
k rollout status deploy/web-lb --timeout=300s >/dev/null || exit 1
k port-forward svc/web-lb 3001:3001 >/dev/null 2>&1 & pid=$!
i=0; until curl -sf -o /dev/null http://localhost:3001/login; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "the web app never came up behind the balancer" >&2; exit 1; }; sleep 3
done
start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
rc=0
node tests/e2e/oidc_refresh/check.mjs || rc=$?   # 1: signed out, a request sent to /login, or one pod unused
refreshes=$(docker logs --since "$start" giodat-oidc-oidc-1 2>&1 | grep -c 'grant_type=refresh_token' || true)
failures=$(k logs -l app=web --since-time "$start" --tail=-1 2>&1 | grep -c 'refresh failed' || true)
echo "refresh requests at the IdP: $refreshes (one per rotation: 2); refresh failures in the web pods: $failures"
[ "$rc" -eq 0 ] && [ "$refreshes" -eq 2 ] && [ "$failures" -eq 0 ]
