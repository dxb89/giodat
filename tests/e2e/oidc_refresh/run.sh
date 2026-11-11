#!/bin/sh
# make oidc-refresh-check: two web app instances behind a balancer keep an SSO user signed in across token
# rotations, with one refresh request per rotation at the IdP (their refreshes shared through Redis, DESIGN_LOG 38).
# Switches compose to the mock provider and the two instances for ~4 minutes, then always back to the dev setup.
set -eu
cd "$(dirname "$0")/../../.."
F="-f docker-compose.yml -f docker-compose.oidc.yml -f tests/e2e/oidc_refresh/docker-compose.yml"
restore() {
  docker compose $F rm -sf web-lb oidc >/dev/null 2>&1 || true
  docker compose up -d --scale web=1 >/dev/null
  echo "compose is back to the dev setup"
}
trap restore EXIT
trap 'exit 130' INT TERM

docker compose $F up -d --build --scale web=2
docker compose $F up -d --no-deps --force-recreate web-lb   # after both instances: nginx resolves their names at start
i=0; until curl -sf -o /dev/null http://localhost:3001/login; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "the web app never came up behind the balancer" >&2; exit 1; }; sleep 3
done

start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
rc=0
node tests/e2e/oidc_refresh/check.mjs || rc=$?   # 1: signed out, a request sent to /login, or one instance unused
refreshes=$(docker compose $F logs --no-log-prefix --since "$start" oidc 2>&1 | grep -c 'grant_type=refresh_token' || true)
failures=$(docker compose $F logs --no-log-prefix --since "$start" web 2>&1 | grep -c 'refresh failed' || true)
echo "refresh requests at the IdP: $refreshes (one per rotation: 2); refresh failures in the web apps: $failures"
[ "$rc" -eq 0 ] && [ "$refreshes" -eq 2 ] && [ "$failures" -eq 0 ]
