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

# the owner's login for CNPG (it wants a basic-auth Secret; the app's postgres-owner Secret holds the same password)
resource "kubernetes_secret_v1" "postgres_superuser" {
  metadata {
    name      = "postgres-superuser"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  type = "kubernetes.io/basic-auth"
  data = { username = "postgres", password = var.postgres_password }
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
      initdb    = { database = "search", owner = "search", postInitSQL = ["ALTER ROLE search NOLOGIN"] }
      resources = { requests = { cpu = "100m", memory = "256Mi" }, limits = { memory = "1Gi" } }
    }
    backups = { enabled = false } # a later step: base backups + WAL to the object store
  })]
  depends_on = [helm_release.cnpg_operator] # its CRDs first
}
