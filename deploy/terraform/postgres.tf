# Postgres through the CloudNativePG operator (ADR 34): a primary and a streaming replica, failover by the
# operator. The kind overlay deletes the base's StatefulSet and makes its `postgres` Service a name for CNPG's
# `giodat-pg-rw` (DNS alias for a Service IP the operator keeps on the primary), so
# every DATABASE_URL stays as it is. The migrate Job's init container (db-roles) connects as the superuser
# (`postgres`) to make the roles, then migrate as the schema owner `giodat_owner` (no superuser); the services as
# `giodat` (member of giodat_app: invariant 7b).

resource "helm_release" "cnpg_operator" {
  name             = "cnpg"
  repository       = "https://cloudnative-pg.github.io/charts"
  chart            = "cloudnative-pg"
  version          = "0.29.1" # operator 1.30.1
  namespace        = "cnpg-system"
  create_namespace = true
}

# Backups go through the Barman Cloud plugin (CNPG-I): CNPG 1.31 removes the built-in method. The plugin's TLS between
# the operator and its sidecars needs cert-manager. Both pinned; the plugin lives next to the operator.
resource "helm_release" "cert_manager" {
  name             = "cert-manager"
  repository       = "https://charts.jetstack.io"
  chart            = "cert-manager"
  version          = "v1.21.3"
  namespace        = "cert-manager"
  create_namespace = true
  values           = [yamlencode({ crds = { enabled = true } })]
}

resource "helm_release" "barman_cloud" {
  name       = "barman-cloud"
  repository = "https://cloudnative-pg.github.io/charts"
  chart      = "plugin-barman-cloud"
  version    = "0.9.0" # plugin v0.16.0
  namespace  = helm_release.cnpg_operator.namespace
  depends_on = [helm_release.cert_manager, helm_release.cnpg_operator]
}

variable "pgbackups_ca_cert" {
  description = "The backups store's CA (deploy/pgbackups/setup.sh writes it)"
  type        = string
  default     = "~/.config/giodat/pgbackups/tls/ca.crt"
}

# the backups store's CA certificate: public, not a secret (the chart's endpointCA reads a Secret)
resource "kubernetes_secret_v1" "pgbackups_ca" {
  metadata {
    name      = "pgbackups-ca"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { "ca.crt" = file(pathexpand(var.pgbackups_ca_cert)) }
}

resource "helm_release" "postgres" {
  name       = "giodat-pg"
  repository = "https://cloudnative-pg.github.io/charts"
  chart      = "cluster"
  version    = "0.9.0"
  namespace  = kubernetes_namespace_v1.giodat.metadata[0].name
  values = [yamlencode({
    fullnameOverride = "giodat-pg" # the cluster's name: pods giodat-pg-1, -2; label cnpg.io/cluster=giodat-pg
    type             = "postgresql"
    mode             = "standalone"
    version          = { postgresql = "16" }
    cluster = {
      instances             = 2                                      # primary + replica: failover to practise
      imageName             = "ghcr.io/cloudnative-pg/postgresql:16.15@sha256:34cd4159d07b3410a1b29da35072e2e927a0905e717a61afa3814624a2e8859a" # compose's version
      storage               = { size = "2Gi" }
      enableSuperuserAccess = true # db-roles (the migrate Job's init container) makes the roles, as in compose
      superuserSecret       = "postgres-superuser"
      # CNPG requires an owner role and makes it a login (Secret giodat-pg-app); nothing uses it, so it may not log in
      initdb = { database = "search", owner = "search", postInitSQL = ["ALTER ROLE search NOLOGIN"] }
      plugins = [{ # the WAL archiver: the plugin, into the ObjectStore the chart makes from `backups`
        name          = "barman-cloud.cloudnative-pg.io"
        isWALArchiver = true
        # its own folder per cluster generation (variables.tf): never another cluster's history
        parameters = { barmanObjectName = "giodat-pg-backups", serverName = "giodat-pg-${var.pg_backup_generation}" }
      }]
      resources = { requests = { cpu = "100m", memory = "256Mi" }, limits = { memory = "1Gi" } }
    }
    backups = {
      enabled             = true
      method              = "plugin" # the Barman Cloud plugin (the built-in barmanObjectStore goes in CNPG 1.31)
      pluginConfiguration = { name = "barman-cloud.cloudnative-pg.io" }
      target              = "prefer-standby" # base backups from the replica: the primary keeps serving
      provider            = "s3"
      # outside the cluster (deploy/pgbackups, ADR 51): losing the cluster doesn't lose its backups. HTTPS with
      # the store's own CA (pgbackups-ca)
      endpointURL     = "https://pgbackups:8433"
      endpointCA      = { create = false, name = kubernetes_secret_v1.pgbackups_ca.metadata[0].name, key = "ca.crt" }
      destinationPath = "s3://pg-backups/giodat-pg"
      secret          = { create = false, name = "postgres-backup" }
      wal             = { compression = "gzip", encryption = "" } # SeaweedFS has no server-side encryption
      data            = { compression = "gzip", encryption = "" }
      scheduledBackups = [{
        name                 = "daily"
        schedule             = "0 0 2 * * *" # 02:00 (seconds first)
        backupOwnerReference = "self"
        method               = "plugin"
        pluginConfiguration  = { name = "barman-cloud.cloudnative-pg.io" }
      }]
      retentionPolicy = "7d"
    }
    # PgBouncer in front of the primary (ADR 47): the app's DATABASE_URL (charts/secrets app-db) goes through
    # it; the migrate Job (db-roles as `postgres`, then migrate as giodat_owner) uses the primary itself (migrate holds a session
    # advisory lock, which transaction mode can't keep). Pinned to compose's PgBouncer.
    poolers = [{
      name      = "rw"
      type      = "rw"
      poolMode  = "transaction"
      instances = 2
      parameters = {
        max_prepared_statements = "200" # psycopg prepares a statement after its 5th use
        max_client_conn         = "500"
        default_pool_size       = "20"
      }
      template = { spec = { containers = [{ name = "pgbouncer", image = "ghcr.io/cloudnative-pg/pgbouncer:1.25.1@sha256:e6ddfe22d845e603825e235dd8334b21ecd125abea2a2172478f556b8dee2bb8" }] } }
    }]
  })]
  depends_on = [helm_release.cnpg_operator, helm_release.barman_cloud, helm_release.secrets] # CRDs, Secrets first
}
