#!/bin/sh
# Starts the lab's OpenBao and gets it ready; safe to rerun (after a restart it only unseals).
#   deploy/openbao/setup.sh            then:  . ~/.config/giodat/openbao/env   (BAO_ADDR, BAO_CACERT, BAO_TOKEN)
# Lab shortcuts, said plainly: one unseal key (production: several shares, or auto-unseal by a KMS/HSM), kept in
# ~/.config/giodat/openbao/init.json next to the root token (production: neither on disk; the root token revoked).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dir=${OPENBAO_HOME:-$HOME/.config/giodat/openbao}
umask 077
mkdir -p "$dir/tls" && chmod 700 "$dir"
if [ ! -s "$dir/tls/server.crt" ]; then            # the lab's own CA and the server's certificate
  openssl req -x509 -newkey rsa:3072 -nodes -days 825 -subj "/CN=giodat lab CA" \
    -keyout "$dir/tls/ca.key" -out "$dir/tls/ca.crt" 2>/dev/null
  openssl req -newkey rsa:3072 -nodes -subj "/CN=openbao" -keyout "$dir/tls/server.key" -out "$dir/tls/server.csr" 2>/dev/null
  printf 'subjectAltName=DNS:openbao,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' > "$dir/tls/ext"
  openssl x509 -req -in "$dir/tls/server.csr" -CA "$dir/tls/ca.crt" -CAkey "$dir/tls/ca.key" -CAcreateserial \
    -days 825 -extfile "$dir/tls/ext" -out "$dir/tls/server.crt" 2>/dev/null
  # on the host only the owner reaches these (the parent directory is 700); inside the container the mounted tls folder
  # is all there is, and its user (openbao, not the mapped root) must read the key: so the files are 644 in a 755 folder
  chmod 755 "$dir/tls"; chmod 644 "$dir/tls"/*.crt "$dir/tls/server.key"; rm -f "$dir/tls/server.csr" "$dir/tls/ext"
fi
OPENBAO_TLS="$dir/tls" docker compose -f "$here/docker-compose.yml" up -d --wait
export BAO_ADDR=https://127.0.0.1:8200 BAO_CACERT="$dir/tls/ca.crt"
bao() { docker exec -i -e BAO_TOKEN giodat-openbao-openbao-1 bao "$@"; }   # the token by name: never in argv
if ! bao status -format=json 2>/dev/null | grep -q '"initialized": true'; then
  # init.json is the only copy of the unseal key and the root token: never overwrite it, and only keep a complete one
  [ ! -s "$dir/init.json" ] || { echo "OpenBao says it isn't initialised, but $dir/init.json exists: stopping" >&2; exit 1; }
  bao operator init -key-shares=1 -key-threshold=1 -format=json > "$dir/init.json.new"
  mv "$dir/init.json.new" "$dir/init.json"
fi
key=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["unseal_keys_b64"][0])' "$dir/init.json")
# the key to the API on stdin (printf is a shell builtin): never in a process's arguments, which `ps` shows
bao status -format=json 2>/dev/null | grep -q '"sealed": false' || printf '{"key": "%s"}' "$key" |
  curl -sf --cacert "$dir/tls/ca.crt" -X PUT --data @- https://127.0.0.1:8200/v1/sys/unseal >/dev/null
token=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["root_token"])' "$dir/init.json")
# the bao CLI reads BAO_*, Terraform's vault provider VAULT_* (OpenBao speaks Vault's API)
printf 'export BAO_ADDR=https://127.0.0.1:8200 BAO_CACERT=%s/tls/ca.crt BAO_TOKEN=%s\n' "$dir" "$token" > "$dir/env"
printf 'export VAULT_ADDR=$BAO_ADDR VAULT_CACERT=$BAO_CACERT VAULT_TOKEN=$BAO_TOKEN\n' >> "$dir/env"
echo "OpenBao ready and unsealed; for the CLI and Terraform: . $dir/env"
