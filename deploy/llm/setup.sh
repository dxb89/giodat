#!/bin/sh
# The model service for the kind lab (DESIGN_LOG 55): the key, the certificate, the containers. Idempotent: rerun it
# after a reboot or to check it. Needs OpenBao unsealed (deploy/openbao/setup.sh), the kind cluster's network, and the
# model in compose's volume (`make ollama-seed`). Writes ~/.config/giodat/llm (your user only): key.map and tls/
# (ca.crt is what the cluster trusts).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dir=${LLM_HOME:-$HOME/.config/giodat/llm}
umask 077
mkdir -p "$dir/tls" && chmod 700 "$dir"
. "${OPENBAO_ENV:-$HOME/.config/giodat/openbao/env}"
bao() { docker exec -i -e BAO_TOKEN giodat-openbao-openbao-1 bao "$@"; }   # the token by name: never in argv
bao status >/dev/null 2>&1 || { echo "OpenBao is sealed or down: run deploy/openbao/setup.sh first" >&2; exit 1; }
docker volume inspect giodat-dev_ollama-models >/dev/null 2>&1 || { echo "no model volume: run make ollama-seed" >&2; exit 1; }
# the API key lives in OpenBao (ESO gives it to the APIs: giodat/llm); made here once, never overwritten
key=$(bao kv get -mount=giodat -field=ollama_api_key llm 2>/dev/null || true)
if [ -z "$key" ]; then
  key=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  printf '{"ollama_api_key": "%s"}' "$key" | bao kv put -mount=giodat -cas=0 llm - >/dev/null
fi
printf '"Bearer %s" 1;\n' "$key" > "$dir/key.map.new"
changed=1; cmp -s "$dir/key.map.new" "$dir/key.map" 2>/dev/null && changed=0
mv "$dir/key.map.new" "$dir/key.map"
# its own CA, and a server certificate for the names the cluster and this machine use (as deploy/pgbackups)
if [ ! -s "$dir/tls/server.crt" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=giodat llm CA" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout "$dir/tls/ca.key" -out "$dir/tls/ca.crt" 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=llm" \
    -keyout "$dir/tls/server.key" -out "$dir/tls/server.csr" 2>/dev/null
  printf '%s\n' "subjectAltName=DNS:llm,DNS:localhost,IP:127.0.0.1" "basicConstraints=critical,CA:FALSE" \
    "keyUsage=critical,digitalSignature" "extendedKeyUsage=serverAuth" "authorityKeyIdentifier=keyid" \
    > "$dir/tls/san.ext"
  openssl x509 -req -in "$dir/tls/server.csr" -CA "$dir/tls/ca.crt" -CAkey "$dir/tls/ca.key" -CAcreateserial \
    -days 3650 -extfile "$dir/tls/san.ext" -out "$dir/tls/server.crt" 2>/dev/null
  rm -f "$dir/tls/server.csr" "$dir/tls/san.ext"
  changed=1
fi
LLM_CONFIG="$dir" docker compose -f "$here/docker-compose.yml" up -d
# nginx reads the key and certificate at start: restart the gateway when they changed
[ "$changed" = 0 ] || LLM_CONFIG="$dir" docker compose -f "$here/docker-compose.yml" restart gateway >/dev/null
url=https://127.0.0.1:8436/api/chat
code() { curl -s -o /dev/null -w '%{http_code}' --cacert "$dir/tls/ca.crt" "$@"; }
i=0; until [ "$(code -X POST "$url")" = 401 ]; do i=$((i+1)); [ $i -lt 30 ] || { echo "gateway not answering" >&2; exit 1; }; sleep 2; done
# without the key: refused; with it: Ollama answers (400: an empty request, but it got through)
[ "$(printf 'header = "Authorization: Bearer %s"\n' "$key" | code -K - -X POST -d '{}' "$url")" = 400 ] \
  || { echo "the key didn't get through to Ollama" >&2; exit 1; }
# the cluster uses it from the next apply on: source this beside OpenBao's and the state's env (deploy/terraform)
printf 'export TF_VAR_llm_backend=ollama\n' > "$dir/env"
echo "model service ready: https://llm:8443 (cluster), https://127.0.0.1:8436 (here); its CA: $dir/tls/ca.crt"
echo "for kind: . $dir/env before terraform apply (llm_backend=ollama)"
