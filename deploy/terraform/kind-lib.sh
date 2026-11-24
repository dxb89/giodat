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

# sh has no local variables: the functions' own are prefixed (_kw_, _kj_, _ks_), so a caller's are never overwritten
kind_wait() {   # <what> <tries> <seconds between> <command...>: until the command succeeds
  _kw_what=$1 _kw_tries=$2 _kw_pause=$3; shift 3
  _kw_i=0
  until "$@" >/dev/null 2>&1; do
    _kw_i=$((_kw_i + 1)); [ "$_kw_i" -lt "$_kw_tries" ] || { echo "$_kw_what never came up" >&2; return 1; }
    sleep "$_kw_pause"
  done
}
kind_settled() {   # every Deployment rolled out, no pod still terminating, and that unchanged for KIND_SETTLE_S (90)
  # make kind-up waits for the rollouts it starts, but a second one can follow (Reloader restarting what a refreshed
  # Secret feeds), and a port-forward is bound to one pod: forward only once nothing moves
  _ks_window=${KIND_SETTLE_S:-90} _ks_prev="" _ks_since=$(date +%s) _ks_start=$(date +%s)
  case $_ks_window in ''|*[!0-9]*) echo "KIND_SETTLE_S must be a number of seconds, not '$_ks_window'" >&2; return 1;; esac
  while :; do
    # `|` after every field: a Deployment at 0 replicas has no updated/available counts, and a missing field prints
    # nothing (space-separated columns would shift); empty counts as 0
    _ks_now=$(k get deploy -o jsonpath='{range .items[*]}{.metadata.name}|{.metadata.generation}|{.status.observedGeneration}|{.status.updatedReplicas}|{.status.availableReplicas}|{.spec.replicas}|{.status.replicas}|{"\n"}{end}' 2>/dev/null) || _ks_now=""
    _ks_done=$(printf '%s\n' "$_ks_now" | awk -F'|' 'NF > 1 { n++; if ($2 != $3 || $4+0 != $6+0 || $5+0 != $6+0 || $7+0 != $6+0) bad++ } END { print (n && !bad) ? "yes" : "no" }')
    _ks_gone=$(k get pods -o jsonpath='{range .items[*]}{.metadata.deletionTimestamp}{"\n"}{end}' 2>/dev/null | grep -c .)
    if [ "$_ks_done" != yes ] || [ "$_ks_gone" != 0 ] || [ "$_ks_now" != "$_ks_prev" ]; then
      _ks_prev=$_ks_now _ks_since=$(date +%s)
    elif [ $(($(date +%s) - _ks_since)) -ge "$_ks_window" ]; then
      return 0
    fi
    [ $(($(date +%s) - _ks_start)) -lt 900 ] || { echo "the Deployments never settled for ${_ks_window}s in 15 min" >&2; return 1; }
    sleep 5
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

kind_warm_model() {   # the local model loaded and kept for 30 min, so the stack tests' asks don't wait for its load
  # (a cold model's first answer took 75-90 s, past web-e2e's 45 s: STATUS). From inside the API, with its own
  # settings: the key never leaves the pod. Not fatal: a model service down shows in the tests themselves
  _km_out=$(timeout 330 kubectl --context kind-lab -n giodat exec -q deploy/api -- python -c '
import json, os, ssl, sys, urllib.request
if os.environ.get("LLM_BACKEND") != "ollama":
    raise SystemExit(0)
ctx = ssl.create_default_context(cafile=os.environ.get("OLLAMA_CA_CERT") or None)
# /api/chat, the one path the model service lets through (deploy/llm); no messages: it loads, answers nothing
req = urllib.request.Request(os.environ["OLLAMA_URL"].rstrip("/") + "/api/chat",
                             json.dumps({"model": os.environ["OLLAMA_MODEL"], "messages": [], "keep_alive": "30m"}).encode(),
                             {"content-type": "application/json", "authorization": "Bearer " + os.environ.get("OLLAMA_API_KEY", "")})
try:
    urllib.request.urlopen(req, timeout=300, context=ctx).read()
except Exception as exc:   # its class only: nothing of the request (its key) is printed
    print(type(exc).__name__)
    raise SystemExit(1)' 2>&1) \
    || echo "warming the model failed (the asks may be slow):" \
            "$(printf '%s\n' "${_km_out:-no answer, or timed out}" | grep -v '^command terminated' | tail -1 | cut -c1-200)" >&2
}

kind_llm_timeout() {   # the APIs' own LLM budget (load-probe needs it; compose's comes from `docker compose exec`)
  k exec deploy/api -- printenv LLM_TIMEOUT_S 2>/dev/null || echo 30
}
