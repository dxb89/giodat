# Sourced by the kind-*.sh scripts (`. deploy/terraform/kind-lib.sh`): what reaching the kind lab takes, in one place.
# POSIX sh. Every function returns non-zero with a message on stderr; the caller decides to exit.

# kubectl in the app's namespace on the lab's cluster, and in Argo CD's
k() { kubectl --context kind-lab -n giodat "$@"; }
kind_argo() { kubectl --context kind-lab -n argocd "$@"; }

# port-forwards started by kind_forward, stopped by kind_stop_forwards (put it in the script's EXIT trap)
kind_pids=""
kind_forward() {   # <namespace> <service> <local port> <remote port>
  kubectl --context kind-lab -n "$1" port-forward "svc/$2" "$3:$4" >/dev/null 2>&1 &
  kind_pids="$kind_pids $!"
}
kind_stop_forwards() { [ -z "$kind_pids" ] || kill $kind_pids 2>/dev/null; kind_pids=""; }

# sh has no local variables: the functions' own are prefixed (_kw_, _kj_), so a caller's are never overwritten
kind_wait() {   # <what> <tries> <seconds between> <command...>: until the command succeeds
  _kw_what=$1 _kw_tries=$2 _kw_pause=$3; shift 3
  _kw_i=0
  until "$@" >/dev/null 2>&1; do
    _kw_i=$((_kw_i + 1)); [ "$_kw_i" -lt "$_kw_tries" ] || { echo "$_kw_what never came up" >&2; return 1; }
    sleep "$_kw_pause"
  done
}
kind_api_ready() {   # the API answers ready through its forward on localhost:8000
  kind_wait "the API (through the forward)" 30 2 sh -c 'curl -s -m 3 localhost:8000/readyz | grep -q "\"status\":\"ok\""'
}

kind_jwt_secret() {   # prints the APIs' dev JWT secret from OpenBao; none (sealed, say) is an error, never ""
  _kj_secret=$(. ~/.config/giodat/openbao/env && \
    docker exec -e BAO_TOKEN giodat-openbao-openbao-1 bao kv get -mount=giodat -field=jwt-secret api-auth)
  [ -n "$_kj_secret" ] || { echo "no jwt-secret from OpenBao (sealed? sh deploy/openbao/setup.sh)" >&2; return 1; }
  printf '%s' "$_kj_secret"
  unset _kj_secret
}

kind_edge_ca() {   # <file>: the lab CA that signed the edge's certificate (HTTPS through Traefik)
  kubectl --context kind-lab -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > "$1" \
    && [ -s "$1" ] || { echo "no edge CA from cert-manager" >&2; return 1; }
}

kind_llm_timeout() {   # the APIs' own LLM budget (load-probe needs it; compose's comes from `docker compose exec`)
  k exec deploy/api -- printenv LLM_TIMEOUT_S 2>/dev/null || echo 30
}
