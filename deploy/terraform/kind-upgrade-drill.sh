#!/bin/sh
# `make kind-upgrade-drill` (STATUS: kind closer to production, g): an upgrade rehearsed under traffic. Requests keep
# arriving through the edge, a signed-in user's API reads among them (Postgres, Elasticsearch); the app rolls back to
# the previous release's images (PREVIOUS, default Gitea's main: what was last released), so the old code runs against
# this release's schema (invariant 16: migrations only expand, `migrate` accepts ones from a newer release), then
# make kind-up rolls this tree in again. Passes only if both deploys end synced and healthy and no request failed.
# The previous images run under this tree's manifests (the previous release may predate kind's overlay); a release
# before 9fb9aeb (2026-11-12: kind's hardening, Elasticsearch over TLS) can't run on kind at all. ~15 minutes.
# Not covered (DESIGN_LOG 59): `migrate` applying a migration while the old code serves (kind already runs the new
# schema), and writes (the traffic only reads).
#   make kind-upgrade-drill [PREVIOUS=<git ref>]
set -u
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
previous=${PREVIOUS:-origin/main}
git fetch -q origin || exit 1
ref=$(git rev-parse --verify -q "$previous^{commit}") || { echo "no commit $previous" >&2; exit 1; }
tmp=$(mktemp -d)
load=""
cleanup() {
  echo stop > "$tmp/stop"; [ -z "$load" ] || wait "$load" 2>/dev/null
  git worktree remove --force "$tmp/src" 2>/dev/null
  docker rmi -f giodat-previous-web giodat-previous-admin-web giodat-previous-s3-event-adapter \
    localhost:5001/giodat:previous localhost:5001/giodat-web:previous localhost:5001/giodat-admin-web:previous \
    localhost:5001/giodat-adapter:previous >/dev/null 2>&1   # local copies; the registry keeps its `previous` tag
  rm -rf "$tmp"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
: > "$tmp/stop"
# the previous release's images, built from its own checkout (the web apps by its compose file, as kind-up does),
# tagged `previous` in the lab registry: a tag, so the registry's cleanup keeps them
echo "building $previous ($(git rev-parse --short "$ref"))"
git worktree add -q --detach "$tmp/src" "$ref" || exit 1
docker build -q --label com.docker.compose.project=giodat-previous -t localhost:5001/giodat:previous "$tmp/src" >/dev/null || exit 1
(cd "$tmp/src" && docker compose -p giodat-previous build -q web admin-web s3-event-adapter) || exit 1
docker tag giodat-previous-web localhost:5001/giodat-web:previous
docker tag giodat-previous-admin-web localhost:5001/giodat-admin-web:previous
docker tag giodat-previous-s3-event-adapter localhost:5001/giodat-adapter:previous
for i in giodat giodat-web giodat-admin-web giodat-adapter; do
  docker push -q "localhost:5001/$i:previous" >/dev/null || exit 1
done
# this tree's images built now, before the traffic, as production builds before it deploys: kind-up then finds them in
# the build cache, and a build competing for this machine's CPU with the rollout can't stall the pods (a 10 s timeout)
docker build -q --label com.docker.compose.project=giodat-dev -t giodat:dev . >/dev/null && docker compose build -q web admin-web s3-event-adapter || exit 1
# the traffic: the edge's CA, and a token for a user of the drill's own tenant (signed with the APIs' secret, as
# make kind-e2e's tokens are)
kubectl --context kind-lab -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d \
  > "$tmp/ca" || exit 1
. ~/.config/giodat/openbao/env
# (the secret in a shell variable, given on stdin by printf, a builtin: in no process's arguments)
secret=$(docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth) \
  && [ -n "$secret" ] || { echo "no jwt-secret from OpenBao (sealed? sh deploy/openbao/setup.sh)" >&2; exit 1; }
(umask 077; printf '%s' "$secret" | uv run python -c '
import sys, time
import jwt
now = int(time.time())
print(jwt.encode({"sub": "drill", "tenant_id": "upgrade-drill", "iss": "giodat-dev", "aud": "giodat",
                  "email": "drill@upgrade-drill.test", "email_verified": True, "iat": now, "exp": now + 7200},
                 sys.stdin.read().strip(), algorithm="HS256"))' > "$tmp/token") || exit 1
unset secret
uv run python deploy/terraform/kind-traffic.py "$tmp/stop" "$tmp/ca" "$tmp/token" &
load=$!
sleep 10
status=0
echo "rolling back to $previous"
deploy/terraform/kind-deploy.sh previous "$previous's ($(git rev-parse --short "$ref"))" \
  || { echo "the rollback failed: rolling forward anyway, so kind ends on this tree" >&2; status=1; }
echo "rolling forward to this tree"
AUTO_APPROVE=1 deploy/terraform/kind-up.sh >"$tmp/kind-up.log" 2>&1 || { tail -20 "$tmp/kind-up.log" >&2; status=1; }
sleep 10
echo stop > "$tmp/stop"
wait "$load" || status=1
load=""
[ "$status" -eq 0 ] && echo "PASS: rolled back to $previous and forward again, no request failed"
exit "$status"
