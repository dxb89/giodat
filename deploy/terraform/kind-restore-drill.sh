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
# the live cluster's folder in the store (its generation: variables.tf pg_backup_generation)
server=$(k get cluster giodat-pg -o jsonpath='{.spec.plugins[0].parameters.serverName}') && [ -n "$server" ] || exit 1
before=$(q "$primary" "$counts") || exit 1
# the latest changes into a segment of their own, then wait until the archiver has stored it outside the cluster
seg=$(q "$primary" "select pg_walfile_name(pg_switch_wal())") || exit 1
i=0; until [ "$(q "$primary" "select last_archived_wal >= '$seg' from pg_stat_archiver")" = t ]; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "WAL $seg wasn't archived in 5 minutes: the backups store?" >&2; exit 1; }
  sleep 5
done
after_switch=$(q "$primary" "$counts") || exit 1   # writes meanwhile: the restore may hold any count in between
echo "live (tenants|users|files|versions|audit events): $before, after the switch: $after_switch"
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
        parameters: {barmanObjectName: giodat-pg-backups, serverName: $server}
YAML
start=$(date +%s)
k wait --for=condition=Ready "cluster/$drill" --timeout=900s >/dev/null || { echo "the drill cluster never became ready" >&2; exit 1; }
echo "restored in $(( $(date +%s) - start )) s"
after=$(q "$drill-1" "$counts") || exit 1
echo "restored (tenants|users|files|versions|audit events): $after"
between() {  # each of the restore's counts lies between the live ones before and after the switch
  echo "$1 $2 $3" | awk '{n = split($1, a, "|"); split($2, b, "|"); split($3, r, "|")
    for (i = 1; i <= n; i++) { lo = a[i] < b[i] ? a[i] : b[i]; hi = a[i] < b[i] ? b[i] : a[i]
      if (r[i] + 0 < lo + 0 || r[i] + 0 > hi + 0) exit 1 } }'
}
between "$before" "$after_switch" "$after" || { echo "the restored data differs from the live data" >&2; exit 1; }
echo "PASS: the backups outside the cluster restore, with every row"
