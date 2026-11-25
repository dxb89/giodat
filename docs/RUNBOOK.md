# Recovery runbook

What to do when something breaks. Commands are for the compose stack (`docker compose ...`: rootless Docker on the
dev VM; prefix `sudo` where Docker needs root, but never on the dev VM, where it reaches a different daemon);
in production run the same `python -m giodat ...` commands as one-off jobs of the same image,
with the same environment as the named service.

Two facts make most recoveries simple, and one makes long outages dangerous:

- **Postgres is the source of truth.** Elasticsearch, Kafka and the search results are derived from
  it (and the artifacts in storage). Anything derived can be rebuilt; Postgres has to be restored.
- **Every pipeline step is idempotent.** Re-sending a message, re-running a stage or rebuilding the
  index is always safe. When in doubt, re-run.
- **An outage doesn't fail files; stopping a stage's workers does.** When a dependency is down
  (Elasticsearch, Kafka, storage, ClamAV, the `extractor`), the stage's workers report it and the
  reconciler stops counting attempts for that stage: waiting files wait it out, however long, and resume on
  their own (`StageStalled` / `StageOutageLong` fire meanwhile; files show "taking longer than usual").
  Nothing to do but fix the dependency. **But if you stop a stage's workers on purpose** (a planned
  rebuild), nobody reports anything: the stage's outage flag goes stale, the reconciler counts again and
  fails the waiting files within about an hour: **stop the reconciler too**
  (`docker compose stop worker-reconciler`) and start it after the workers
  (`docker compose start worker-reconciler`). That's safe: pending uploads and stuck files just wait,
  and it catches up when it starts.

## First look

1. `curl -s localhost:8000/readyz`: which dependency is down. Only Postgres makes the API unready;
   the others show `"ok": false` while the API keeps serving what it can.
2. Prometheus alerts (http://localhost:9090/alerts) and the table below.
3. Logs are JSON with a `trace_id`: grep one id to follow a file from upload to indexed
   (`docker compose logs --no-color | grep <trace_id>`).

| Alert | Means | Go to |
|---|---|---|
| `OutboxBacklog` | events aren't reaching Kafka | [Kafka](#kafka-down-or-its-data-lost) |
| `PipelineDeadLetters`, `FilesFailingAfterRetries` | messages gave up | [Dead letters](#dead-letters-and-failed-files) |
| `PipelineRetryStorm`, `StageSlow`, `ConsumerLagHigh` | a stage fails or can't keep up | [A stage is stuck or slow](#a-stage-is-stuck-or-slow) |
| `WorkerDown` | a worker isn't scraped for 5 min: its work stops (the reconciler: no stall alerts either) | [A worker is down](#a-worker-is-down) |
| `StageStalled` | files wait at a stage and none got through for `STUCK_AFTER_S` + 5 min | [A stage is stuck or slow](#a-stage-is-stuck-or-slow); files wait, they don't fail |
| `StageOutageLong` | a stage has reported a dependency down for over an hour | [The outage section](#a-stage-has-reported-an-outage-for-an-hour) |
| `StorageEventsLost` | storage notifications missing; the reconciler covers it | [Storage events lost](#storage-events-lost) |
| `HighErrorRate`, `SearchLatencyHigh` | API errors or slow search | `/readyz`, then the dependency's section |
| `RateLimiterBackendErrors` | Redis down; limits are off (fail open) | [Redis](#redis-down) |
| `KafkaLagUnmonitored` | `kafka-exporter` down: lag alerts are blind | [The lag exporter down](#the-lag-exporter-down) |
| `AuthFailureBurst`, `AccessDeniedBurst`, `IpGuardCutOff`, `EdgeRefusingRequests`, `MalwareUploaded`, `DeleterRefusedMessage` | a security signal | [Security alerts](#security-alerts) |
| `PostgresBackupFailed`, `PostgresBackupStale`, `PostgresWalArchivingFailing` | the restore point is getting old | [Postgres backups failing](#postgres-backups-failing) |
| `HousekeepingNotCompleting`, `HousekeepingJobFailing`, `PeriodicJobFailing`, `BillingPushBehind` | a job fails every run | their sections below |

Every alert's `runbook_url` names its section here (`tests/unit/test_docs.py` checks).

## Elasticsearch lost or corrupt

Search and ask fail (500/503); uploads, downloads and sharing keep working, and new files queue in
Kafka until the index is back (the index workers report the outage: nothing fails meanwhile).

1. Bring up an empty cluster.
2. Stop the index writers and the reconciler (the rebuild can take hours, see above):
   `docker compose stop worker-index worker-acl worker-deleter worker-reconciler`.
3. Rebuild from Postgres + artifacts and point the `chunks` alias at it:
   `docker compose run --rm -e ES_USERNAME=giodat-admin -e ES_PASSWORD=<the admin user's password> worker-index python -m giodat reindex --into chunks-v<N> --swap`
   (as Elasticsearch's admin user: the index worker's own may not create indices; compose's dev password is in
   `init-es`, the kind lab's in the `es-user-admin` Secret)
   (on an empty cluster there's no alias yet: `--swap` creates it). Add `--route-by-tenant --shards N`
   if the old index was routed (`ES_ROUTE_BY_TENANT=true`).
4. Start them again: `docker compose start worker-index worker-acl worker-deleter worker-reconciler`.
   Their queued messages replay idempotently.
5. Check: `/readyz` (elasticsearch and embedder ok), `make search-eval` or a few searches.

Rate: ~4–7 chunks/s on the CPU embedding service (README "Embeddings"): 100k chunks take hours. The
report's `missing_artifacts` lists files whose extracted text is gone from storage: those users have
to upload again.

The same procedure fixes an index that drifted (stale ACLs, chunks of deleted files): rebuild into a
new index, swap, delete the old one (`curl -u giodat-admin -X DELETE localhost:9200/<old>`: as the admin user, curl asks for its password).

## Kind: Argo CD doesn't sync, or a Service has no route

`kubectl -n argocd get application giodat -o yaml`: `status.conditions` and `operationState.message` say why.
- A hook failed (`migrate` first): its Job's log in Loki (`{pod=~"migrate-.*"}`); fix, `make kind-up` again.
  "a table it changes stayed busy" (ADR 69): a long query or transaction held a table the migration changes for
  ~2 minutes (the Job's log names the migration; its file, the table). Find who holds that table (`SELECT a.pid, now()
  - a.xact_start, a.state, a.query FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE l.relation =
  '<table>'::regclass`), let it finish or end it (`pg_terminate_backend(pid)`), and deploy again; nothing of the
  migration was applied.
- "Failed to load target state": Argo can't render `lab` (a kustomize error: `kubectl kustomize
  --load-restrictor LoadRestrictionsNone deploy/k8s/overlays/kind`) or reach Gitea (`docker network connect --alias
  gitea kind gitea-server-1`; `make kind-up` does it).
- A Service doesn't answer while its pods are ready: kube-proxy's log (`kubectl -n kube-system logs -l
  k8s-app=kube-proxy`). "Message too long" means it runs in iptables mode: `make kind-up` switches it to nftables.
- A sync stuck "waiting for completion of hook …" (a hook Job that can never succeed): end the operation first.
  Patching the Application's status doesn't (the controller rewrites it), and deleting the hook Jobs hangs on Argo's
  finalizer while the operation waits on them. Terminate it through Argo's API (what `argocd app terminate-op` does):
  ```bash
  kubectl -n argocd port-forward svc/argocd-server 8090:80 &
  TOK=$(kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d \
    | python3 -c 'import json,sys; print(json.dumps({"username": "admin", "password": sys.stdin.read()}))' \
    | curl -s -X POST localhost:8090/api/v1/session -H 'Content-Type: application/json' -d @- \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
  curl -X DELETE -H 'Content-Type: application/json' -H "Authorization: Bearer $TOK" \
    localhost:8090/api/v1/applications/giodat/operation        # 200; the phase becomes Failed, "Operation terminated"
  kill %1; unset TOK
  ```
  Then fix the cause, delete the hook Jobs if they're left, and `make kind-up`.
- To change something by hand for a test, pause auto-sync first (`kubectl -n argocd patch application giodat
  --type=json -p '[{"op":"remove","path":"/spec/syncPolicy/automated"}]'`); `make kind-up` turns it back on
  (Terraform doesn't notice the change), or `kubectl -n argocd patch application giodat --type=merge -p
  '{"spec":{"syncPolicy":{"automated":{"prune":true,"selfHeal":true}}}}'`.

## Kind: Elasticsearch stays yellow, a replica unassigned

`_cluster/allocation/explain` (as the `elastic` user, its password on stdin: `curl -K-`) names the decider. Disk
watermarks are the usual one on kind: its nodes see the host's shared disk (kind sets them in free space, ADR
60; free host disk first). ECK restarts nodes only while the cluster is green, so a config change can't fix a yellow
cluster by itself: set the same watermark values as a transient cluster setting (`PUT _cluster/settings`), and ECK
continues once the replica is placed.

## Kind: Kafka has to be re-formed (a static quorum)

Strimzi can't add controllers to a static quorum. With the pipeline idle (no unsent `outbox` row, no version in a
pipeline status), pause the operator (`kubectl -n giodat annotate kafka giodat strimzi.io/pause-reconciliation=true`),
delete the node pool and its volumes, remove the annotation, and apply the chart again (unchanged files don't
trigger an upgrade: bump its version in `Chart.yaml`). The Kafka resource keeps the cluster id and certificates; the
operators recreate topics, users and ACLs (the anonymous-acl hook on the chart's upgrade). Consumers start from
`earliest`, so nothing published after the re-form is skipped.

## Kind: reading a pod's logs after it's gone

`kubectl logs` loses a pod's logs when a rollout or a crash replaces it. On kind they're in Loki for 7 days
(deploy/terraform/README.md "Logs"): `{pod="<name>"}`, or follow a request with `| json | trace_id="<id>"`.

## Postgres lost: restore from backup

Postgres holds files, versions, shares, tenants, quota and the audit log. Restore it from your
backups (the managed service's point-in-time recovery; compose has none: a lost `pg-data` volume
means starting over). On the kind lab the restore is rehearsed: `make kind-restore-drill` bootstraps a new CNPG
cluster from the store outside the cluster (`deploy/pgbackups`: the latest base backup plus the archived WAL; its
`bootstrap.recovery` with the Barman Cloud plugin's `externalClusters` entry is the recipe for a real restore) and
compares its rows with the live ones (2026-11-18: identical, restored in 60 s). After restoring to time T:

1. Stop every app service first, so nothing writes to the old database meanwhile.
2. Roles are per cluster, not per database: in a new cluster (or after a logical restore) run
   `python -m giodat db-roles` as a superuser first (kind: the migrate Job does; compose: `init-db-roles`): it makes
   `giodat_owner` and the services' login `giodat` again and hands the schema back to the owner. Then
   `python -m giodat migrate --status`, as `giodat_owner`, must show nothing pending or changed; `migrate` brings a
   restore from an older release up to date.
3. **Rebuild the search index** (previous section): it holds files and shares from after T that the
   database no longer knows. Search already hides them (every result is re-checked against Postgres),
   but facets and ranking are off until the rebuild.
4. Start the services. Unsent outbox rows from before T are re-published (idempotent); Kafka messages
   about files from after T find no record and are skipped.

**On the kind lab** (CloudNativePG, `deploy/terraform/postgres.tf`): WAL is archived continuously and a base backup
taken daily into `s3://pg-backups/giodat-pg` of the backups store outside the cluster (`deploy/pgbackups`: if it's
down after a reboot, `deploy/pgbackups/setup.sh`; the cluster keeps its WAL until the archive answers); restore into a
**new** cluster, check it, then point `postgres` at it
(the overlay's ExternalName) or copy back. The drill, verified 2026-11-11 with the built-in method and again through the Barman Cloud plugin (each about 41 s,
every count equal, a row written after the base backup present):

```bash
kubectl -n giodat get backups          # completed base backups; the restore needs one taken after archiving worked
kubectl -n giodat apply -f - <<'YAML'
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata: {name: giodat-pg-drill, namespace: giodat}
spec:
  instances: 1
  imageName: <the live cluster's: kubectl -n giodat get cluster.postgresql.cnpg.io giodat-pg -o jsonpath='{.spec.imageName}'>
  storage: {size: 2Gi}
  bootstrap:
    recovery: {source: origin}          # latest point; add recoveryTarget: {targetTime: "..."} for time T
  externalClusters:
    - name: origin
      plugin:                           # the Barman Cloud plugin, from the ObjectStore the backups use
        name: barman-cloud.cloudnative-pg.io
        parameters: {barmanObjectName: giodat-pg-backups, serverName: <the generation to restore, giodat-pg-N>}
YAML
# compare with the live cluster, then remove the drill: kubectl -n giodat delete cluster.postgresql.cnpg.io giodat-pg-drill
# a row written just before the drill is there only once its WAL segment is archived (up to ~2 min): wait for it in
# s3://pg-backups/giodat-pg/giodat-pg-<generation>/wals/ first
```

**Every cluster archives under its own generation** (`pg_backup_generation`, deploy/terraform/variables.tf:
`giodat-pg-<n>`; generation 1, until 2026-11-18, was plain `giodat-pg`). After a restore, or after building the
cluster fresh, bump it before the new cluster archives: Barman refuses to write into another cluster's history
("Expected empty archive" in the backup sidecar's log, `PostgresWalArchivingFailing` fires). The older generations
stay in the store, restorable by their names, and CNPG's retention (7 days) never prunes them: it prunes only the
current serverName. **Delete an old generation** once the current one alone covers the retention, that is once its
oldest base backup is older than 7 days (then every point the retention promises is in it); until then the old one
holds the earlier points. Check, then delete (the backups store, `deploy/pgbackups`):

```sh
echo "fs.ls /buckets/pg-backups/giodat-pg/<current generation>/base" | docker exec -i giodat-pgbackups-pgbackups-1 weed shell
echo "fs.rm -r /buckets/pg-backups/giodat-pg/<old generation>" | docker exec -i giodat-pgbackups-pgbackups-1 weed shell
```

Deleted data in an old generation stays restorable until then (security class 9).

A base backup can only be restored if every WAL segment from its start was archived: "WAL file ... does not exist"
means it began before archiving worked (on the lab, the first segments after enabling backups were lost while the
bucket and its identity were being set up). Take a new backup (a `Backup` resource) once
`kubectl -n giodat get cluster.postgresql.cnpg.io giodat-pg -o jsonpath='{.status.conditions}'` shows
ContinuousArchiving True, and restore from that.

What is lost: everything after T (uploads, new versions, shares, audit events). Files uploaded after T
stay in storage with no record (orphans: "Orphaned storage objects" finds them; read before deleting). Files deleted after T
come back as records whose bytes are gone: downloads fail, and `reindex` lists them under
`missing_artifacts`.

## Kafka down or its data lost

**Down:** the API keeps accepting uploads (events wait in the Postgres outbox; `OutboxBacklog` fires)
and search keeps working; nothing moves through the pipeline. When Kafka is back the relay sends the
backlog and the workers catch up. Nothing fails meanwhile (the reconciler checks Kafka and doesn't count
while it's down).

**Data lost** (topics recreated, offsets gone): events already marked sent are gone.

1. Recreate the topics, the users and their ACLs (lost with Kafka's data): `docker compose run --rm kafka-setup`
   (the kind lab: Strimzi's operators recreate them from the KafkaTopic and KafkaUser resources).
2. Files waiting in `uploaded` / `scanned` / `extracted` recover by themselves: the reconciler
   re-publishes their message after `STUCK_AFTER_S`.
3. Shares and deletes are not reconciled: their index updates (`files.acl`, `files.deleted`) are lost.
   Rebuild the index ([above](#elasticsearch-lost-or-corrupt)) so it matches Postgres. Storage objects
   of files deleted in that window remain (see "Gaps").

## Dead letters and failed files

A message goes to `files.dlq` after the quick retries and every retry tier (`RETRY_TIERS`) failed, or
at once for a permanent error. Read them:

```
# as the admin on the broker's own listener (every client logs in; the anonymous user may only write SeaweedFS's topic)
docker compose exec kafka sh -c 'printf "security.protocol=SASL_PLAINTEXT\nsasl.mechanism=PLAIN\nsasl.jaas.config=%s\n" \
  "$KAFKA_LISTENER_NAME_BROKER_PLAIN_SASL_JAAS_CONFIG" > /tmp/admin.properties && /opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server kafka:9095 --consumer.config /tmp/admin.properties --topic files.dlq --from-beginning --timeout-ms 5000'
```
(On the kind lab: the same with the `giodat-admin` user's `sasl.jaas.config` and Strimzi's CA, as the
`kafka-anonymous-acl` job in `deploy/terraform/charts/kafka` does.)

Each entry has `stage`, `error`, `trace`, `attempts` and the original `value`. Fix the cause (a bug, a
dependency, a config error), then:

- **Files still in a stage** (`uploaded`, `scanned`, `extracted`) are re-published by the reconciler
  after `STUCK_AFTER_S`. Each dead letter counts as an attempt; after `MAX_STAGE_ATTEMPTS` the file is
  marked `failed`. Fix the cause before that and they finish by themselves.
- **Files marked `failed`** (`reason_code` `stuck` or a stage's verdict) stay failed, by design (their bytes are
  gone: "Gaps"). The user uploads again (a failed upload doesn't block it as a duplicate).
- **Dead-lettered `acl` / `deleted` messages:** replay them ("Replaying the dead letter queue"); a lost deletion's
  bytes are found by the sweep ("Orphaned storage objects").

## A stage is stuck or slow

- `ConsumerLagHigh` / `StageSlow` for one stage: is its worker running
  (`docker compose ps`), and what does it log?
- **`worker-extract`:** the `extractor` must be healthy (`docker compose ps extractor`). With several
  extract workers sharing one extractor, `--concurrency` must be at least the worker count (else
  requests are answered "busy" and retried).
- **`worker-index` exits with "the search index holds X vectors, but the embedder is Y":** the
  configured model doesn't match the live index. Either set `EMBEDDING_MODEL` back, or rebuild the
  index with the new model ([above](#elasticsearch-lost-or-corrupt)). Its messages wait in Kafka.
- **`worker-index` slow:** embedding is CPU-bound (~4–7 chunks/s for everyone). A large backlog
  doesn't fail files (the reconciler counts it as `backlog`), it just takes time. More CPU or the
  service's GPU image helps; more index workers don't.
- **`worker-scan`:** ClamAV must be up; on first start it loads signatures for minutes.
- **`RetrierLagging`:** retries go back to their stage over a minute late: `worker-retrier` is down (`WorkerDown` too)
  or behind. Nothing is lost (the retry topics hold them); files take longer. Its log, then restart it.

## Embedding service down

Search answers keyword-only (`giodat_search_vector_skipped_total{reason="embedder_error"}`),
`/readyz` shows `embedder` not ok, indexing is retried. Restart it
(`docker compose restart embeddings`); it loads the model from its volume. If the volume was lost
it downloads the model again (~470 MB, needs internet).

If that download keeps breaking ("error decoding response body", then "Could not start ORT backend"): fetch the
file on the host, resuming, check it, and put it where the service's cache expects it (revision and checksum: the
`embeddings` service's `--revision` in `docker-compose.yml`, the file's sha256 on Hugging Face):

```bash
R=614241f622f53c4eeff9890bdc4f31cfecc418b3; S=ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665
U=https://huggingface.co/intfloat/multilingual-e5-small/resolve/$R/onnx/model.onnx
until curl -sfL -C - -o model.onnx "$U"; do sleep 5; done; echo "$S  model.onnx" | sha256sum -c -
docker compose stop embeddings
docker run --rm -v giodat-dev_embeddings-models:/data -v "$PWD":/src:ro busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec sh -c "
  M=/data/models--intfloat--multilingual-e5-small; mkdir -p \$M/blobs \$M/snapshots/$R/onnx
  rm -f \$M/blobs/$S.*; cp /src/model.onnx \$M/blobs/$S
  ln -sf ../../../blobs/$S \$M/snapshots/$R/onnx/model.onnx"
docker compose start embeddings   # ready in seconds: /readyz shows embedder ok
```

## A user purge that never finished

A purge is a job for the deleter (ADR 37): the user was deactivated at once, and the audit log gets
`admin.user_purge_done` when every file is deleted and every share revoked. No such entry after a while: look for
the deleter's `sending message <user id> to DLQ` error (a purge job's key is the user id). The user stays deactivated
meanwhile, nothing half-deleted is lost. Fix the cause, then purge again (the console, or
`python -m giodat admin user-purge <user id>`): it's idempotent and carries on with what's left. A purge sent by a
new API to an older deleter dead-letters the same way (deploy the workers first).

The deleter also refuses a purge Postgres holds no request for (ADR 49): the deleter logs `purge: refused, no
request recorded` and counts `giodat_deleter_refused_total{kind="purge"}`. Expected for a forged message (find who
wrote it: the retry topics, `kafka/access.json`); for a real purge that's a purge queued by a release before migration
015 (no `purge_requested_at`), or a user reactivated meanwhile (that withdraws the request). Purge again: it records
the request and carries on. A `kind="file"` refusal is a deletion for something Postgres still holds live: never
expected from the outbox, so investigate it as an attack.

## Housekeeping not completing

`HousekeepingNotCompleting`: no housekeeping run has finished with every job done for over 3 hours (it runs hourly);
`HousekeepingJobFailing` names a job that failed 3 times in 3 hours. Its pod is up (else `WorkerDown`), but a job
fails every run, or a run hangs. Each job runs on its own, so the others go on; what waits is what the failing one
does (the usage rollup: billing's daily numbers; the billing close; the audit purge). Look at housekeeping's log for
`housekeeping: <job> failed` and its traceback: a statement timeout (a backlog too big for one statement: batch it,
STATUS "Housekeeping"), a dependency down (Postgres, storage), or a code bug. No log line at all for hours: the run
hangs (a storage call without a timeout?): restart the pod (`kubectl -n giodat rollout restart deploy/worker-housekeeping`;
compose: `docker compose restart worker-housekeeping`). Every job is idempotent and catches up on its next run: the
usage rollup re-rolls yesterday, and a missed day bills no storage, never an estimate (ADR 62).

## A periodic job failing

`PeriodicJobFailing` (pages): the relay or the reconciler is up (else `WorkerDown`) but no run has finished for over
10 minutes (`giodat_periodic_last_success_timestamp_seconds{task}`): every run raises, or one hangs (no log line
for minutes: restart the pod). The relay: nothing leaves the
outbox (`OutboxBacklog` follows), so no stage gets new work. The reconciler: stalled files aren't retried or failed,
and the stall alerts it feeds go quiet. Read the job's log for `<task> failed` and its traceback (kind: `kubectl -n
giodat logs deploy/worker-relay` or `deploy/worker-reconciler`; compose: `docker compose logs worker-relay`): Postgres
or Kafka down (fix that first: both jobs resume on their own, every run idempotent), a statement timeout, or a code
bug (roll back the release). Housekeeping has its own alerts ("Housekeeping not completing").

## Billing periods not reaching the provider

`BillingPushBehind`: a closed period of a linked tenant has waited over a day (ADR 53). Housekeeping retries
every run, so once the cause is gone it catches up on its own; nothing is lost meanwhile (the closed rows are the
queue). Check housekeeping's `billing: push failed` warnings (with `tenant_id` and `period`) and
`giodat_billing_push_failed_total`: the provider down, refusing (a wrong `billing_customer_id`: an operator fixes it on
the tenant), or `BILLING_PROVIDER` empty on housekeeping. A retry can't bill twice: every report carries
`<tenant>:<period>:<meter>` as its idempotency key. Never re-open or edit a closed period to fix a push; a wrong number
is an adjustment.

## The backups store's certificate (kind lab)

`deploy/pgbackups` serves HTTPS with its own CA, valid 10 years. To renew (or after the CA's key leaked):
`rm -r ~/.config/giodat/pgbackups/tls`, `deploy/pgbackups/setup.sh` (a new CA and certificate, the store restarted),
`terraform apply` (the cluster's `pgbackups-ca` Secret), then a rolling restart of the Postgres cluster
(`kubectl annotate cluster.postgresql.cnpg.io giodat-pg kubectl.kubernetes.io/restartedAt=$(date -u +%FT%TZ)
--overwrite`): the backup sidecar reads the CA only when its pod starts. Check: the cluster's `ContinuousArchiving`
condition is True again.

**A replica that crash-loops instead** (`KubePodNotReady` on `giodat-pg-<n>`, restarts climbing; found 2026-11-12):
an instance that was once the primary archives its leftover WAL when it starts, and a pod that predates the CA (or
store) change has no CA to do it with: `barman-cloud-wal-archive` fails ("SSL validation failed ... No such file or
directory"), the startup probe kills it, and a rolling restart that only restarts the container never gives it the new
spec. Delete the pod (`kubectl -n giodat delete pod giodat-pg-<n>`): CNPG recreates it from the current spec on the
same volume, and it catches up as a replica. Check: the cluster "in healthy state", `ContinuousArchiving` True.

## Kind: names stop resolving after the machine resumed (kind lab)

Found 2026-11-13 after the dev VM was suspended: pods crash-looping with "host not found" / "Temporary failure in name
resolution" (files-proxy, Strimzi's entity operator, Elasticsearch), CoreDNS running, `/readyz` failing. Traffic
between nodes still worked (TCP), but a worker couldn't reach any pod on another node (the CoreDNS pods are on the
control plane): rootless Docker's bridge stopped forwarding between the nodes' pod networks. Restarting kindnet and
kube-proxy didn't help. Restart the node containers (the data is on their volumes, as after a reboot):
`docker compose stop` first (one stack at a time), then `docker restart lab-control-plane lab-worker lab-worker2`.
Check: a worker reaches a CoreDNS pod (`docker exec lab-worker curl -s http://<coredns pod ip>:8080/health`),
`/readyz` ok after a few minutes (storage and Elasticsearch last). ICMP doesn't work between nodes under rootless
Docker: test with TCP, never ping.

## Compose: everything unready after Postgres was recreated

`/readyz` says postgres is down, PgBouncer logs `server login has been failing` and dials an address Postgres no
longer has (a new image recreated it, with a new address; PgBouncer's DNS answers are cached for Docker DNS's 600 s).
`docker compose restart pgbouncer` (`make up` does it after every start). The kind lab doesn't have this: CNPG's
pooler dials a Service, whose address never changes.

## Redis down

Rate limits are off while it's down (`RATE_LIMIT_FAIL_OPEN=true`, `RateLimiterBackendErrors` fires);
a suspension or deactivation reaches the other API processes only after `IDENTITY_CACHE_TTL_S` (30 s), not at once
(the identity broadcast is down: `giodat_identity_broadcast_failed_total` counts it, the API logs warnings);
everything else works. Restart it; limits resume, and each API process reconnects and drops its identity cache. Set `RATE_LIMIT_FAIL_OPEN=false` to refuse requests
instead (an outage then becomes a full API outage).

## Audit writes failing

Postgres refusing `audit_events` inserts (a full disk, a lock held on the table, a broken grant) fails downloads,
searches, asks and billing exports, and also sharing, admin actions and billing adjustments: those commit with their
event or not at all (ADR 68), so they answer 500 and change nothing. File uploads and deletes go on, their events
lost (`giodat_audit_write_errors_total`, the API's "audit write failed" logs); a purge's last step is retried
through the retry tiers, then dead-lettered ("A user purge that never finished"). `HighErrorRate` fires. A refused
request logs "unhandled error on <method> <path>" with the Postgres error (500), or "dependency timeout on ..." (503)
when the insert timed out; neither counts as an audit write error. Fix the cause (disk, the grant: `\dp
audit_events` as the owner should show `giodat_app=ar`); users retry. Apart from a dead-lettered purge, nothing to
replay: a refused change was never made.

## A worker is down

`WorkerDown` (pages): a worker (a pipeline stage, the relay, the retrier, the reconciler, housekeeping) hasn't been
scraped for 5 minutes, or on Kubernetes its Deployment has no available pod. Its work stops; nothing is lost (its
messages wait in Kafka, the outbox in Postgres), and it catches up when it's back. The reconciler down also silences
the stall alerts. Find why: kind `kubectl -n giodat get pods`, `describe pod` (OOMKilled, image pull, a probe), the
log in Loki for a pod that's gone ("Kind: reading a pod's logs after it's gone"); compose `docker compose ps` and
`docker compose logs <worker>`. Fix the cause, then restart it (`kubectl -n giodat rollout restart deploy/<worker>`;
`docker compose up -d <worker>`).

## A stage has reported an outage for an hour

`StageOutageLong`: a stage's workers have reported a dependency down for over an hour (`giodat_stage_outage`), so its
waiting files wait (they don't fail). Fix the dependency (its section here: storage, Kafka, Elasticsearch, the
embedding service; ClamAV and the `extractor`: "A stage is stuck or slow"). If the dependency works for everything
else, the stage's own check is wrong: its log says what it pings and why that failed ("not answering"); a storage
ping needs read rights on the bucket the stage's key reads (ADR 70's step 2 found one that couldn't).

## Storage events lost

`StorageEventsLost`: the reconciler finalized over 10 uploads in an hour, which means storage's notifications aren't
arriving (each upload is then finalized `RECONCILE_AFTER_S` late, not lost). Check the chain: SeaweedFS's filer
notifications (its `notification.toml`: kind's chart values, compose's `seaweedfs/`), the topic `seaweedfs_filer`,
and `s3-event-adapter`'s log (it turns them into `s3-events`); on AWS, the bucket's notification configuration.

## The lag exporter down

`KafkaLagUnmonitored`: `kafka-exporter` (compose) or Strimzi's exporter (kind) isn't scraped, so `ConsumerLagHigh`
can't fire. Restart it (`docker compose restart kafka-exporter`; kind: `kubectl -n giodat rollout restart
deploy/giodat-kafka-exporter`); meanwhile watch `StageStalled` and `StageSlow`, which don't need it.

## Security alerts

Security signals, each a ticket unless it pages. Every one starts the same way: the audit log
(`GET /v1/audit`, the consoles' Audit pages) and the API's logs for the window, by client address and user.

### AuthFailureBurst

Over 30 rejected tokens a minute for 5 minutes. Credential stuffing or token guessing (many addresses, many users),
a client with an expired or wrong token on a loop (one address, one client), or the IdP: its keys rotated while
the API cached old ones (fixed within the JWKS cache's 5 minutes) or it issues tokens the API's `JWT_ISSUER` /
`JWT_AUDIENCE` don't accept. The per-IP auth-failure guard already slows each address (`IpGuardCutOff`); block an
address at the edge if one stands out.

### AccessDeniedBurst

Over 30 forbidden (403) requests a minute for 5 minutes: someone trying files or admin routes they may see but not
use, often one signed-in user. First rule out the harmless cause: a deactivated user or a suspended tenant gets 403
while its token is still valid, so a client of one that keeps retrying fires this too (the admin log shows the
deactivation or suspension). Otherwise find the user in the audit log and the logs: a script with the wrong role, or
probing.
A compromised account: deactivate it (`admin user-deactivate`, the console), which ends its access at once (within
`IDENTITY_CACHE_TTL_S`, 30 s, if Redis is down).

### IpGuardCutOff

The per-IP guard refused over 50 requests in 10 minutes (`scope` `ip`: a flood; `ip_auth_fail`: an address sending
bad tokens). The guard is doing its job; act if it persists: block the address at the edge. One address for a whole
office or the web apps (everyone sharing a bucket) means `TRUSTED_PROXIES` misses a proxy (README "Rate limits").

### EdgeRefusingRequests

The edge (kind's Traefik) refused over 50 requests in 10 minutes before they reached the API: 429, one address over
its per-address rate (`edge-middlewares.yaml`); 503, too many in flight at once. A flood is the edge doing its job;
legitimate traffic refused means the limits are too low for real use, or many users share one address.

### MalwareUploaded

The scan quarantined malware in the last 15 minutes. Find the upload: the audit log (`file.upload_started`, or `version.upload_started` for a new version: by whom),
its version `rejected` with `reason_code` `malware`; it stays in `uploads-quarantine` for 30 days, never reachable by
users. Was the account compromised, and did that user upload or share anything else? Talk to the tenant's admin;
deactivate the account if it isn't theirs.

### DeleterRefusedMessage

Pages. The deleter refused a deletion or purge Postgres doesn't back: the outbox never sends one, so a forged message
(ADR 49): someone with Kafka write rights on `files.deleted` (a compromised worker or credential). Treat it as an
incident: which client wrote it (Kafka's ACLs in `kafka/access.json` say who may; the broker's logs); contain it by
stopping that service (kind: pause Argo CD's self-heal first, "Kind: Argo CD doesn't sync", then `kubectl -n giodat
scale deploy/<it> --replicas=0`; compose: `docker compose stop <it>`): its work waits, nothing is lost. Rotating a
Kafka user's password has no written procedure yet ("Rotating credentials" lacks Kafka: STATUS). Check the
dead-letter queue and retry topics for more. A `kind="purge"` refusal can also be benign: "A user purge that never finished".

## Postgres backups failing

`PostgresBackupFailed` (pages): the latest base backup failed and none succeeded since; `PostgresBackupStale`: none
for over 26 hours (the schedule is daily); `PostgresWalArchivingFailing` (pages): an instance can't archive its WAL,
so point-in-time recovery stops at the last archived segment (the RPO grows). Check, on kind: `kubectl -n giodat get
backups` (the failed one's status), the cluster's `ContinuousArchiving` condition (`kubectl -n giodat get
cluster.postgresql.cnpg.io giodat-pg -o jsonpath='{.status.conditions}'`), the backup sidecar's log, and the backups
store (`deploy/pgbackups`: down after a reboot? `setup.sh`; its certificate: "The backups store's certificate";
"Expected empty archive": a rebuilt cluster archiving into another's history, bump `pg_backup_generation`, "Postgres
lost"). Once archiving works, take a base backup (a `Backup` resource) so the restore window starts again.

## Storage (S3 / SeaweedFS) down

Uploads, downloads and the pipeline stop; search still works (it reads Elasticsearch and Postgres).
When storage is back, uploads in `pending` are finalized by the reconciler (or expire after
`PENDING_TTL_S`), and stuck stages are re-published. Files waiting in a stage don't fail meanwhile; the same
goes for a ClamAV or `extractor` outage.

## Rotating credentials

| Credential | Who has it | How |
|---|---|---|
| Postgres login (`giodat`) | every app service | `ALTER ROLE giodat PASSWORD '...'`, update `DATABASE_URL`, restart the services one by one (new connections use the new password; open ones keep working until closed). For zero downtime create a second login in `giodat_app`, move services to it, drop the old one. |
| Storage keys | per service (`seaweedfs/s3.json`) | Add the new key to the identity's `credentials` list (an identity can hold several), restart `seaweedfs`, move the service to the new key, then remove the old one. On AWS: a second access key per IAM user, same order. |
| `JWT_SECRET` (dev, HS256) | `api`, `api-internal`, the web apps' `DEV_JWT_SECRET` | Change all together; every session and token becomes invalid, everyone signs in again. Production uses `JWT_JWKS_URL`: the IdP rotates keys, the API refetches on an unknown `kid` (cached 5 min). |
| `ANTHROPIC_API_KEY` | `api`, `api-internal` | Set the new key, restart both, revoke the old one. |

**On the kind lab** the values live in OpenBao (`deploy/openbao`, ADR 42): change them there and nowhere else.
ESO copies the change into the Secret within a minute and Reloader restarts the workloads that use it. First
`. ~/.config/giodat/openbao/env` and `b() { docker exec -i -e BAO_TOKEN giodat-openbao-openbao-1 bao "$@"; }`. A new
value goes in on stdin (never on a command line); each change is a new version (`b kv rollback -mount=giodat
-version=<n> <path>` undoes it):

```bash
printf '{"search": "%s"}' "$(openssl rand -hex 24)" | b kv patch -mount=giodat elasticsearch -
```

| Credential (OpenBao path, field) | Also do | Notes |
|---|---|---|
| Elasticsearch user (`elasticsearch`, its name) | nothing | ECK rereads Elasticsearch's users; Reloader restarts the pods that log in as it (checked: the APIs, 12 s) |
| Session keys (`web-auth`, `web` / `admin_web` / `operator_web`) | nothing | that app's users sign in again |
| JWT key (`api-auth`, `jwt-secret`) | nothing | every token and dev session becomes invalid |
| Storage key (`storage`, the identity) | nothing | the S3 gateway (it reads the keys only at start) and the service restart together (checked: 74 s); a request in flight may fail once and is retried |
| Postgres app login (`postgres`, `app_password`) | **first** `ALTER ROLE giodat PASSWORD '<new>'` in the primary, then the patch | else the services restart with a password Postgres refuses |
| Postgres schema owner (`postgres`, `schema_owner_password`) | **first** `ALTER ROLE giodat_owner PASSWORD '<new>'` in the primary, then the patch | else the next migrate Job logs in with a password Postgres refuses (db-roles never resets one) |
| Postgres superuser (`postgres`, `owner_password`) | the patch only | CNPG applies it (the Secret carries `cnpg.io/reload`: without that label CNPG ignored the change, found 2026-11-11); db-roles (the migrate Job's init container) uses it next run |
| Redis password (`redis`, `password`) | nothing | Valkey and every client restart (checked: 102 s); rate-limit counters start over |
| Backup key (`pgbackups`, `cnpg`) | then `deploy/pgbackups/setup.sh` (it writes the key into the store's `s3.json` and restarts the store) | until both have it, archiving fails and WAL waits on the primary; CNPG's plugin reads the Secret per operation |

All rotated together on 2026-11-11 (every value the old Terraform state held), then the stack tests passed. The
Elasticsearch row was also timed alone (above), and the owner row after the label (Postgres took it 32 s after the patch,
the old password refused).

Check a rotation: the ExternalSecret's status (`kubectl -n giodat get externalsecret <name>`), Reloader's log ("Changes
detected in ..."), the service working. If OpenBao is sealed (after a restart: `deploy/openbao/setup.sh`), ESO can't
refresh: the cluster keeps the Secrets it has, rotations wait.

## Terraform's state (kind lab)

The state is in the versioned bucket of `deploy/tfstate` (ADR 43). First `. ~/.config/giodat/tfstate/env` and
`. ~/.config/giodat/openbao/env`.

- **"Error acquiring the state lock"** with no other run going (a run killed mid-way leaves its lock file): check no
  `terraform` runs (`pgrep -a terraform`), then `terraform force-unlock <the Lock ID from the error>`.
- **The bucket doesn't answer** (after a reboot, or the container stopped): `deploy/tfstate/setup.sh` (idempotent).
- **A bad state** (a broken apply, a wrong `state rm`): every write kept the previous version (`terraform state pull`
  shows only the current one). With any S3 client and the env's key, list the versions of `kind-lab/terraform.tfstate`
  in `tfstate` at `https://127.0.0.1:8433` (ListObjectVersions), download the one you want and
  `terraform state push -force <file>`. Then `terraform plan`: it must show what the cluster really differs by.
- **The volume lost** (`docker volume rm giodat-tfstate_data`): the state is gone, the cluster isn't. Rebuild the state
  by `terraform import` of each resource (`terraform plan` lists them as to be created), or recreate the lab.

## Replaying the dead letter queue

Once the cause of the dead letters is fixed (read them: "Dead letters and failed files"), send them back to their
stages; every consumer is idempotent, so a message that already got through is a no-op:

```
docker compose --profile tools run --rm dlq-replay --dry-run    # count them per stage, send nothing
docker compose --profile tools run --rm dlq-replay              # send them back
kubectl -n giodat create job --from=cronjob/dlq-replay dlq-replay-dry-$(date +%s) --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].command += ["--dry-run"]' | kubectl apply -f -   # the kind lab: count
kubectl -n giodat create job --from=cronjob/dlq-replay dlq-replay-$(date +%s)   # the kind lab: send
```

It logs in as `giodat-replay` (reads `files.dlq` as its own group, writes only the stage topics:
`kafka/access.json`), replays every entry (no stage filter, the user's ruling of 2026-11-12: Kafka commits one
offset per partition, so skipping entries would lose them) and stops when the queue is drained. An entry naming a topic that isn't a stage (a forged
one, or the retrier's "invalid envelope") is refused and counted. An entry dead-lettered after the run started (a
permanent error coming straight back) waits for the next run. A file the reconciler already marked `failed` stays
failed: replaying its message is a no-op.

## Orphaned storage objects

After a Postgres restore, or a lost deletion message, objects no live version backs stay in storage. The sweep lists
the untrusted, clean and artifacts buckets (the quarantine expires by itself) and reports every object whose version
isn't live
(missing, or ended), and its artifact:

```
docker compose --profile tools run --rm orphan-sweep             # report only
docker compose --profile tools run --rm orphan-sweep --delete    # delete what it reported
kubectl -n giodat create job --from=cronjob/orphan-sweep orphan-sweep-$(date +%s)   # the kind lab: report
kubectl -n giodat create job --from=cronjob/orphan-sweep orphan-sweep-delete-$(date +%s) --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].command += ["--delete"]' | kubectl apply -f -   # the kind lab: delete
```

Read the report before deleting: right after a bad restore the "orphans" may be the uploads you want back (restore
Postgres properly first). Objects younger than a day are never judged (an upload in flight can look orphaned for a
moment), nor keys the app doesn't make (`unrecognised`). It uses its own storage identity, `sweep` (list and delete in
those three buckets: `seaweedfs/s3.json`). Run it after rolling back across ADR 70's first step: a release before it
deletes an ended version's artifact only from the clean bucket, leaving its copy in `uploads-artifacts`. The report is
the Job's log (`kubectl -n giodat logs job/<name>`). Each tenant whose objects it deleted gets an audit entry
(`storage.orphans_deleted`, by `system`, with the count).

## Moving the old artifacts (ADR 70, 71; once)

Releases before ADR 70's step 2 wrote each artifact (a version's extracted text) to the clean bucket; they still
work from there, but the move ends that. Once step 2 runs on a deployment, and no older pod is left (they would keep
writing clean copies), count, then move:

```
docker compose --profile tools run --rm artifacts-move --dry-run    # count: {"moved": N, "copies_removed": M, "gone": 0, "apply": false}
docker compose --profile tools run --rm artifacts-move              # move
kubectl -n giodat create job --from=cronjob/artifacts-move artifacts-move-dry-$(date +%s) --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].command += ["--dry-run"]' | kubectl apply -f -   # the kind lab: count
kubectl -n giodat create job --from=cronjob/artifacts-move artifacts-move-$(date +%s)   # the kind lab: move
```

It copies each `artifacts/` object of the clean bucket that the artifacts bucket lacks, then deletes it from the clean
one (`moved`); one the artifacts bucket already has is only deleted (`copies_removed`); one deleted meanwhile (its
version ended) is skipped (`gone`). Idempotent: a second run reports zero; after a failure, run it again. A restore
of an old version at the very moment its artifact moves can fail once (a 500): the user restores again. A version deleted while it runs may leave its copy in the artifacts bucket: the orphan sweep (above)
finds it. After the move, a release from before ADR 70's step 1 (which reads only the clean bucket) finds no
artifacts: never roll back that far. It runs as its own storage identity, `artifacts-move`; on kind, run `deploy/openbao/seed.py` before the
deploy that brings it, so its key exists. The report is the Job's log.

## Rolling back a release

A rollback deploys the previous release's code under the current infrastructure: migrations only expand (invariant
16) and so does the platform (Terraform, the kind overlay), so the previous code runs on both; never apply an old
tag's Terraform, which shares this state and would undo what newer releases added. This is what `make
kind-upgrade-drill` rehearses before every release (its first half). On kind, from a clean, current `main` (the
deploy pushes this tree as `lab`, untracked files included), with the tag:

```bash
git fetch -q --tags origin && git tag -l 'v*' --sort=-v:refname | head -3   # a tag cut elsewhere included
git worktree add -q --detach /tmp/rollback <tag>
docker build -q --label com.docker.compose.project=giodat-previous -t localhost:5001/giodat:previous /tmp/rollback
(cd /tmp/rollback && docker compose -p giodat-previous build -q web admin-web s3-event-adapter)
docker tag giodat-previous-web localhost:5001/giodat-web:previous
docker tag giodat-previous-admin-web localhost:5001/giodat-admin-web:previous
docker tag giodat-previous-s3-event-adapter localhost:5001/giodat-adapter:previous
for i in giodat giodat-web giodat-admin-web giodat-adapter; do docker push -q localhost:5001/$i:previous; done
deploy/terraform/kind-deploy.sh previous "<tag>'s"     # this tree's manifests, the tag's images, through Argo CD
git worktree remove --force /tmp/rollback
```

Production: deploy the tag's images with the current manifests and infrastructure. Never roll back across a contract
step's release (one that removed something older code needs: ADR 70's step 3, say); those releases say so in their
notes. Then roll forward with a fixed release, never by editing an old one.

## Gaps (no tool yet)

- **Retry a failed file: not a gap, by design.** A version that ends `failed` has its bytes deleted in the same
  transaction (invariant 6: a failed upload never holds storage outside the quota), so there is nothing left to
  retry. The user uploads again; a failed upload doesn't block it as a duplicate.
