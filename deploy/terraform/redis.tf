# Valkey (Redis's open-source fork, the same protocol: what the clouds now run as managed Redis) through its official
# chart, with a password (DESIGN_LOG 44). It holds only short-lived data: rate-limit counters, the identity broadcast,
# the OIDC refresh cache; no persistence, as compose's redis. Named valkey: the base's `redis` Service is deleted by
# the overlay, and a Helm Service of the same name would collide with it during the switch.
resource "helm_release" "valkey" {
  name       = "valkey"
  repository = "https://valkey.io/valkey-helm/"
  chart      = "valkey"
  version    = "0.12.1" # Valkey 9.1.3
  namespace  = kubernetes_namespace_v1.giodat.metadata[0].name
  values = [yamlencode({
    auth = {
      enabled             = true
      usersExistingSecret = "redis-auth" # ESO, from OpenBao's giodat/redis
      aclUsers            = { default = { permissions = "~* &* +@all" } }
    }
    valkeyConfig = "save \"\"\nappendonly no\nmaxmemory 256mb\nmaxmemory-policy volatile-ttl\n"
    resources    = { requests = { cpu = "50m", memory = "64Mi" }, limits = { memory = "320Mi" } }
    # a rotated password restarts Valkey (Reloader), as it does the clients
    workloadAnnotations = { "reloader.stakater.com/auto" = "true" }
  })]
  depends_on = [helm_release.secrets]
}
