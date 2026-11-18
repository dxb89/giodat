#!/bin/sh
# `make kind-restore-drill` (STATUS: kind closer to production, h): proves the Postgres backups outside the cluster
# (deploy/pgbackups) restore. A brand-new one-instance cluster is bootstrapped from the store alone (the latest base
# backup plus the archived WAL), as after losing the cluster, and its tables must hold what the live ones do. The
# drill cluster, its volume and its network policy are removed however it ends. ~5-10 minutes. Pass = exit 0.
set -u
k() { kubectl --context kind-lab -n giodat "$@"; }
drill=giodat-pg-drill
counts='select (select count(*) from tenants), (select count(*) from users), (select count(*) from files),
               (select count(*) from file_versions), (select count(*) from audit_events)'
q() { k exec "$1" -c postgres -- psql -U postgres -d search -At -c "$2"; }
cleanup() {
  k delete cluster "$drill" --ignore-not-found --wait=true >/dev/null 2>&1
  k delete networkpolicy "$drill" --ignore-not-found >/dev/null 2>&1
  echo "the drill cluster is gone"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
primary=$(k get cluster giodat-pg -o jsonpath='{.status.currentPrimary}') || exit 1
image=$(k get cluster giodat-pg -o jsonpath='{.spec.imageName}') || exit 1
before=$(q "$primary" "$counts") || exit 1
q "$primary" "select pg_switch_wal()" >/dev/null || exit 1   # the latest changes into an archived segment
sleep 15                                                       # ... and archived (the archiver runs on its own)
echo "live (tenants|users|files|versions|audit events): $before"
# the namespace denies all ingress (c1): CNPG's operator must reach the drill instance, as it does the live ones
k apply -f - >/dev/null <<YAML || exit 1
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: $drill}
spec:
  podSelector: {matchLabels: {cnpg.io/cluster: $drill}}
  policyTypes: [Ingress]
  ingress:
    - from: [{namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: cnpg-system}}}]
    - from: [{podSelector: {matchLabels: {cnpg.io/cluster: $drill}}}]
YAML
k apply -f - >/dev/null <<YAML || exit 1
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata: {name: $drill}
spec:
  instances: 1
  imageName: $image
  storage: {size: 2Gi}
  resources: {requests: {cpu: 100m, memory: 256Mi}, limits: {memory: 1Gi}}
  bootstrap:
    recovery: {source: origin}
  externalClusters:
    - name: origin
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters: {barmanObjectName: giodat-pg-backups, serverName: giodat-pg}
YAML
start=$(date +%s)
k wait --for=condition=Ready "cluster/$drill" --timeout=900s >/dev/null || { echo "the drill cluster never became ready" >&2; exit 1; }
echo "restored in $(( $(date +%s) - start )) s"
after=$(q "$drill-1" "$counts") || exit 1
echo "restored (tenants|users|files|versions|audit events): $after"
[ "$before" = "$after" ] || { echo "the restored data differs from the live data" >&2; exit 1; }
echo "PASS: the backups outside the cluster restore, with every row"
