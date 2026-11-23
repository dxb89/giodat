# Sourced by the kind-*.sh scripts (`. deploy/terraform/kind-lib.sh`): what reaching the kind lab takes, in one place.
# POSIX sh. Every function returns non-zero with a message on stderr; the caller decides to exit.

# kubectl in the app's namespace on the lab's cluster
k() { kubectl --context kind-lab -n giodat "$@"; }

# port-forwards started by kind_forward, stopped by kind_stop_forwards (put it in the script's EXIT trap)
kind_pids=""
kind_forward() {   # <namespace> <service> <local port> <remote port>
  kubectl --context kind-lab -n "$1" port-forward "svc/$2" "$3:$4" >/dev/null 2>&1 &
  kind_pids="$kind_pids $!"
}
kind_stop_forwards() { [ -z "$kind_pids" ] || kill $kind_pids 2>/dev/null; kind_pids=""; }

kind_wait() {   # <what> <tries> <seconds between> <command...>: until the command succeeds
  what=$1 tries=$2 pause=$3; shift 3
  i=0
  until "$@" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt "$tries" ] || { echo "$what never came up" >&2; return 1; }
    sleep "$pause"
  done
}
kind_api_ready() {   # the API answers ready through its forward on localhost:8000
  kind_wait "the API (through the forward)" 30 2 sh -c 'curl -s -m 3 localhost:8000/readyz | grep -q "\"status\":\"ok\""'
}

kind_jwt_secret() {   # prints the APIs' dev JWT secret from OpenBao; none (sealed, say) is an error, never ""
  secret=$(. ~/.config/giodat/openbao/env && \
    docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth 2>/dev/null)
  [ -n "$secret" ] || { echo "no jwt-secret from OpenBao (sealed? sh deploy/openbao/setup.sh)" >&2; return 1; }
  printf '%s' "$secret"
  unset secret
}

kind_edge_ca() {   # <file>: the lab CA that signed the edge's certificate (HTTPS through Traefik)
  kubectl --context kind-lab -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > "$1" \
    && [ -s "$1" ] || { echo "no edge CA from cert-manager" >&2; return 1; }
}

kind_llm_timeout() {   # the APIs' own LLM budget (load-probe needs it; compose's comes from `docker compose exec`)
  k exec deploy/api -- printenv LLM_TIMEOUT_S 2>/dev/null || echo 30
}
