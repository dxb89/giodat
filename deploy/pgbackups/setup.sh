#!/bin/sh
# The Postgres backups' store (DESIGN_LOG 51): keys, certificate, the container, the bucket. Idempotent: rerun it after
# a reboot or to check it. Needs OpenBao unsealed (`deploy/openbao/setup.sh`) and the kind cluster's network.
# Writes ~/.config/giodat/pgbackups (your user only): s3.json (both keys) and tls/ (ca.crt is what the cluster trusts).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dir=${PGBACKUPS_HOME:-$HOME/.config/giodat/pgbackups}
umask 077
mkdir -p "$dir/tls" && chmod 700 "$dir"
key() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
. "${OPENBAO_ENV:-$HOME/.config/giodat/openbao/env}"
bao() { docker exec -i -e BAO_TOKEN giodat-openbao-openbao-1 bao "$@"; }   # the token by name: never in argv

bao status >/dev/null 2>&1 || { echo "OpenBao is sealed or down: run deploy/openbao/setup.sh first" >&2; exit 1; }
# CNPG's key lives in OpenBao (ESO gives it to the cluster, giodat/pgbackups); made here once, never overwritten
cnpg=$(bao kv get -mount=giodat -field=cnpg pgbackups 2>/dev/null || true)
if [ -z "$cnpg" ]; then
  cnpg=$(key)
  printf '{"cnpg": "%s"}' "$cnpg" | bao kv put -mount=giodat -cas=0 pgbackups - >/dev/null
fi
# two identities: admin makes the bucket (only here); cnpg reads, writes and lists the backups, in this bucket only.
# shortcut: no versioning or object lock (SeaweedFS's Write would let CNPG's key remove versions anyway, and barman's
# retention deletes every week): a real deployment locks the objects and keeps deletion with another account.
admin=$(python3 -c 'import json,sys; print(next(i for i in json.load(open(sys.argv[1]))["identities"] if i["name"]=="admin")["credentials"][0]["secretKey"])' "$dir/s3.json" 2>/dev/null || key)
cat > "$dir/s3.json.new" <<JSON
{"identities": [
  {"name": "admin", "credentials": [{"accessKey": "pgbackups-admin", "secretKey": "$admin"}], "actions": ["Admin:pg-backups", "Read:pg-backups", "Write:pg-backups", "List:pg-backups"]},
  {"name": "cnpg", "credentials": [{"accessKey": "pgbackups-cnpg", "secretKey": "$cnpg"}], "actions": ["Read:pg-backups", "Write:pg-backups", "List:pg-backups"]}
]}
JSON
changed=1; cmp -s "$dir/s3.json.new" "$dir/s3.json" 2>/dev/null && changed=0
mv "$dir/s3.json.new" "$dir/s3.json"

# its own CA, and a server certificate for the names the cluster and this machine use
if [ ! -s "$dir/tls/server.crt" ]; then
  # proper CA and server extensions: Python 3.13+ (barman in CNPG's sidecar) verifies strictly and refuses a CA
  # without keyUsage
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=giodat pgbackups CA" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout "$dir/tls/ca.key" -out "$dir/tls/ca.crt" 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=pgbackups" \
    -keyout "$dir/tls/server.key" -out "$dir/tls/server.csr" 2>/dev/null
  printf '%s\n' "subjectAltName=DNS:pgbackups,DNS:localhost,IP:127.0.0.1" "basicConstraints=critical,CA:FALSE" \
    "keyUsage=critical,digitalSignature" "extendedKeyUsage=serverAuth" "authorityKeyIdentifier=keyid" \
    > "$dir/tls/san.ext"
  openssl x509 -req -in "$dir/tls/server.csr" -CA "$dir/tls/ca.crt" -CAkey "$dir/tls/ca.key" -CAcreateserial \
    -days 3650 -extfile "$dir/tls/san.ext" -out "$dir/tls/server.crt" 2>/dev/null
  rm -f "$dir/tls/server.csr" "$dir/tls/san.ext"
  changed=1   # a new certificate is read at start only too
fi

PGBACKUPS_CONFIG="$dir" docker compose -f "$here/docker-compose.yml" up -d
# SeaweedFS reads its keys and certificate only at start: restart it when they changed (not on every run: archiving would pause)
[ "$changed" = 0 ] || PGBACKUPS_CONFIG="$dir" docker compose -f "$here/docker-compose.yml" restart pgbackups >/dev/null
url=https://127.0.0.1:8435
s3() { printf 'user = "pgbackups-admin:%s"\n' "$admin" |
  curl -sS -K - --cacert "$dir/tls/ca.crt" --aws-sigv4 "aws:amz:us-east-1:s3" "$@"; }
i=0; until s3 -o /dev/null "$url/" 2>/dev/null; do i=$((i+1)); [ $i -lt 60 ] || { echo "S3 not answering" >&2; exit 1; }; sleep 2; done
[ "$(s3 -o /dev/null -w '%{http_code}' -I "$url/pg-backups")" = 200 ] || s3 -f -X PUT "$url/pg-backups" >/dev/null
echo "backups store ready: https://pgbackups:8433 (cluster), $url (here); its CA: $dir/tls/ca.crt"
