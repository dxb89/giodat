#!/bin/sh
# Terraform's state bucket (DESIGN_LOG 43): keys, certificate, the container, the bucket with versioning. Idempotent:
# rerun it after a reboot or to check it. Writes ~/.config/giodat/tfstate (your user only): s3.json (both keys),
# tls/, and env (Terraform's key and the CA bundle: `. ~/.config/giodat/tfstate/env` before terraform).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dir=${TFSTATE_HOME:-$HOME/.config/giodat/tfstate}
umask 077
mkdir -p "$dir/tls" && chmod 700 "$dir"
key() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }

# two identities: admin makes the bucket (only here); terraform reads and writes the state, in this bucket only.
# shortcut: SeaweedFS files bucket versioning under Write, so Terraform's key could also switch versioning off or
# delete old versions (on AWS: a policy denying s3:PutBucketVersioning and s3:DeleteObjectVersion); this script
# re-enables and checks versioning on every run.
# Written once: never replaced (the running container would keep the old keys while env got new ones).
if [ ! -s "$dir/s3.json" ]; then
  cat > "$dir/s3.json.new" <<JSON
{"identities": [
  {"name": "admin", "credentials": [{"accessKey": "tfstate-admin", "secretKey": "$(key)"}], "actions": ["Admin:tfstate", "Read:tfstate", "Write:tfstate", "List:tfstate"]},
  {"name": "terraform", "credentials": [{"accessKey": "tfstate-terraform", "secretKey": "$(key)"}], "actions": ["Read:tfstate", "Write:tfstate", "List:tfstate"]}
]}
JSON
  mv "$dir/s3.json.new" "$dir/s3.json"
fi
secret() { python3 -c 'import json,sys; print(next(i for i in json.load(open(sys.argv[1]))["identities"] if i["name"]==sys.argv[2])["credentials"][0]["secretKey"])' "$dir/s3.json" "$1"; }

# a self-signed certificate for localhost / 127.0.0.1 (it is its own CA: the env file trusts exactly it)
if [ ! -s "$dir/tls/server.crt" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=giodat tfstate" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" -keyout "$dir/tls/server.key" -out "$dir/tls/server.crt" 2>/dev/null
fi

TFSTATE_CONFIG="$dir" docker compose -f "$here/docker-compose.yml" up -d
url=https://127.0.0.1:8433
# curl signs the requests (SigV4); the key goes in on stdin as curl's config, never in an argument
s3() { k=$1; shift; printf 'user = "%s:%s"\n' "tfstate-$k" "$(secret "$k")" |
  curl -sS -K - --cacert "$dir/tls/server.crt" --aws-sigv4 "aws:amz:us-east-1:s3" "$@"; }
i=0; until s3 admin -o /dev/null "$url/" 2>/dev/null; do i=$((i+1)); [ $i -lt 60 ] || { echo "S3 not answering" >&2; exit 1; }; sleep 2; done
[ "$(s3 admin -o /dev/null -w '%{http_code}' -I "$url/tfstate")" = 200 ] || s3 admin -f -X PUT "$url/tfstate" >/dev/null
# every overwrite of the state keeps the old version: a bad apply or a broken migration can be rolled back
s3 admin -f -X PUT --data-binary @"$here/versioning.xml" "$url/tfstate?versioning" >/dev/null
s3 admin -f "$url/tfstate?versioning" | grep -q "<Status>Enabled</Status>" || { echo "bucket versioning is off" >&2; exit 1; }

cat > "$dir/env" <<ENV
export AWS_ACCESS_KEY_ID=tfstate-terraform
export AWS_SECRET_ACCESS_KEY=$(secret terraform)
export AWS_CA_BUNDLE=$dir/tls/server.crt
ENV
chmod 600 "$dir/env"   # even if an older one was looser
echo "state bucket ready (versioned); before terraform: . $dir/env"
