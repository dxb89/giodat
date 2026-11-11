# Postgres through the CloudNativePG operator (DESIGN_LOG 34): a primary and a streaming replica, failover by the
# operator. The kind overlay deletes the base's StatefulSet and makes its `postgres` Service a name for CNPG's
# `giodat-pg-rw` (DNS alias for a Service IP the operator keeps on the primary), so
# every DATABASE_URL stays as it is. The migrate Job keeps connecting as the owner (`postgres`), the services as
# `giodat` (created by the db-login Job, member of giodat_app: invariant 7b).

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

# the owner's login for CNPG (it wants a basic-auth Secret; the app's postgres-owner Secret holds the same password)
resource "kubernetes_secret_v1" "postgres_superuser" {
  metadata {
    name      = "postgres-superuser"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  type = "kubernetes.io/basic-auth"
  data = { username = "postgres", password = var.postgres_password }
}

# Backups (DESIGN_LOG 40): the cluster streams its WAL and takes a daily base backup into the pg-backups bucket of the
# cluster's own SeaweedFS (practice: a real deployment backs up to storage outside the cluster's failure domain). Its
# own storage identity, the bucket only, appended to the app's identities (s3.json is the app's; compose takes none).
locals {
  pg_backup_identity = {
    name        = "pgbackup"
    credentials = [{ accessKey = "pgbackup-key", secretKey = var.pg_backup_secret_key }]
    actions     = ["Read:pg-backups", "Write:pg-backups", "List:pg-backups"]
  }
}

resource "kubernetes_secret_v1" "postgres_backup" {
  metadata {
    name      = "postgres-backup"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { # the chart's key names
    ACCESS_KEY_ID     = local.pg_backup_identity.credentials[0].accessKey
    ACCESS_SECRET_KEY = var.pg_backup_secret_key
  }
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
      imageName             = "ghcr.io/cloudnative-pg/postgresql:16" # compose's major version; loaded into kind
      storage               = { size = "2Gi" }
      enableSuperuserAccess = true # migrate runs as the owner, as in compose (it creates giodat_app: migration 011)
      superuserSecret       = kubernetes_secret_v1.postgres_superuser.metadata[0].name
      # CNPG requires an owner role and makes it a login (Secret giodat-pg-app); nothing uses it, so it may not log in
      initdb = { database = "search", owner = "search", postInitSQL = ["ALTER ROLE search NOLOGIN"] }
      plugins = [{ # the WAL archiver: the plugin, into the ObjectStore the chart makes from `backups`
        name          = "barman-cloud.cloudnative-pg.io"
        isWALArchiver = true
        parameters    = { barmanObjectName = "giodat-pg-backups" }
      }]
      resources = { requests = { cpu = "100m", memory = "256Mi" }, limits = { memory = "1Gi" } }
    }
    backups = {
      enabled             = true
      method              = "plugin" # the Barman Cloud plugin (the built-in barmanObjectStore goes in CNPG 1.31)
      pluginConfiguration = { name = "barman-cloud.cloudnative-pg.io" }
      target              = "prefer-standby" # base backups from the replica: the primary keeps serving
      provider            = "s3"
      endpointURL         = "http://seaweedfs:8333"
      destinationPath     = "s3://pg-backups/giodat-pg"
      secret              = { create = false, name = kubernetes_secret_v1.postgres_backup.metadata[0].name }
      wal                 = { compression = "gzip", encryption = "" } # SeaweedFS has no server-side encryption
      data                = { compression = "gzip", encryption = "" }
      scheduledBackups = [{
        name                 = "daily"
        schedule             = "0 0 2 * * *" # 02:00 (seconds first)
        backupOwnerReference = "self"
        method               = "plugin"
        pluginConfiguration  = { name = "barman-cloud.cloudnative-pg.io" }
      }]
      retentionPolicy = "7d"
    }
  })]
  depends_on = [helm_release.cnpg_operator, helm_release.barman_cloud] # their CRDs first
}
