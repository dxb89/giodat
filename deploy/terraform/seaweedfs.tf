# SeaweedFS through its official chart (DESIGN_LOG 45): master, volume server, filer and S3 gateway as their own pods,
# one each, as it's run in production; the base's single `weed server` pod is deleted by the overlay, and its
# `seaweedfs` Service becomes a name for the chart's S3 gateway (like postgres and kafka). The keys: ESO's
# seaweedfs-identities (OpenBao). The filer tells Kafka about every object (notification.toml: the event adapter).
# The chart sets no security context: each pod runs as the image's own user (seaweed, 1000, which already owns the
# data: the entrypoint chowned it), non-root, RuntimeDefault seccomp, no privilege escalation, no capabilities
locals {
  seaweedfs_security = {
    podSecurityContext = { enabled = true, runAsUser = 1000, runAsGroup = 1000, runAsNonRoot = true, fsGroup = 1000,
    fsGroupChangePolicy = "OnRootMismatch", seccompProfile = { type = "RuntimeDefault" } }
    containerSecurityContext = { enabled = true, allowPrivilegeEscalation = false, capabilities = { drop = ["ALL"] } }
  }
}

resource "helm_release" "seaweedfs" {
  name       = "seaweedfs"
  repository = "https://seaweedfs.github.io/seaweedfs/helm"
  chart      = "seaweedfs"
  version    = "4.53.0" # SeaweedFS 4.53
  namespace  = kubernetes_namespace_v1.giodat.metadata[0].name
  values = [yamlencode({
    global = { seaweedfs = {
      # the chart's default ClusterRole lets its pods create and delete pods in every namespace (for resizeHook, off
      # below): too much for the service that stores hostile uploads. No role, no API token in its pods.
      createClusterRole            = false
      automountServiceAccountToken = false
    } }
    master = merge(local.seaweedfs_security, {
      replicas          = 1
      volumeSizeLimitMB = 64 # as the base: the default (1000) leaves a 4 GiB disk room for only a few volumes
      data              = { type = "persistentVolumeClaim", size = "1Gi", storageClass = "standard" }
      logs              = { type = "emptyDir" }
    })
    volume = merge(local.seaweedfs_security, {
      replicas            = 1
      dataDirs            = [{ name = "data", type = "persistentVolumeClaim", size = "4Gi", storageClass = "standard", maxVolumes = 0 }]
      resizeHook          = { enabled = false }
      minFreeSpacePercent = 5
    })
    filer = merge(local.seaweedfs_security, {
      replicas           = 1
      data               = { type = "persistentVolumeClaim", size = "1Gi", storageClass = "standard" }
      logs               = { type = "emptyDir" }
      notificationConfig = file("${path.module}/../../seaweedfs/notification.toml")
      s3                 = { enabled = false } # the gateway is its own Deployment (s3 below)
    })
    s3 = merge(local.seaweedfs_security, {
      enabled              = true
      replicas             = 1
      enableAuth           = true
      existingConfigSecret = "seaweedfs-identities" # key seaweedfs_s3_config (charts/secrets)
      logs                 = { type = "emptyDir" }  # not the chart's hostPath (Pod Security "restricted" refuses it)
      # SeaweedFS reads the identities only at start (tried: a changed file isn't reread), so a rotated storage key
      # needs the gateway restarted along with the service using it: Reloader does both
      annotations = { "reloader.stakater.com/auto" = "true" }
    })
  })]
  depends_on = [helm_release.secrets, helm_release.kafka, kubernetes_service_v1.kafka] # the filer's events go to `kafka`
}
