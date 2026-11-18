# Log aggregation on kind (STATUS: kind closer to production, i): every pod's logs in Loki, searchable in Grafana
# (Explore, data source Loki), kept 7 days, including pods a rollout already replaced. Alloy runs on every node and
# tails the kubelet's log files (/var/log/pods), as production collectors do; labels are namespace, app, pod and
# container (low cardinality); the app's JSON fields are parsed at query time:
#   {namespace="giodat", app="api"} | json | trace_id="<id>"
resource "helm_release" "loki" {
  name       = "loki"
  repository = "https://grafana.github.io/helm-charts"
  chart      = "loki"
  version    = "7.6.0" # Loki 3.6.18
  namespace  = kubernetes_namespace_v1.monitoring.metadata[0].name
  timeout    = 900
  values = [yamlencode({
    deploymentMode = "SingleBinary" # one process, its own disk: the lab's size (production: object storage, scaled)
    loki = {
      auth_enabled = false # one tenant; only Grafana and Alloy reach it (the namespace's policy)
      commonConfig = { replication_factor = 1 }
      storage      = { type = "filesystem" }
      schemaConfig = { configs = [{ from = "2026-01-01", store = "tsdb", object_store = "filesystem", schema = "v13",
      index = { prefix = "index_", period = "24h" } }] }
      limits_config    = { retention_period = "168h" }
      compactor        = { retention_enabled = true, delete_request_store = "filesystem" }
      pattern_ingester = { enabled = false }
    }
    singleBinary = {
      replicas    = 1
      persistence = { size = "5Gi" }
      resources   = { requests = { cpu = "100m", memory = "256Mi" }, limits = { memory = "1Gi" } }
    }
    read    = { replicas = 0 }
    write   = { replicas = 0 }
    backend = { replicas = 0 }
    # no gateway, caches, canary, self-test or MinIO: more images and memory than the lab needs
    gateway      = { enabled = false }
    chunksCache  = { enabled = false }
    resultsCache = { enabled = false }
    lokiCanary   = { enabled = false }
    test         = { enabled = false }
    minio        = { enabled = false }
  })]
}

resource "helm_release" "alloy" {
  name       = "alloy"
  repository = "https://grafana.github.io/helm-charts"
  chart      = "alloy"
  version    = "1.16.0" # Alloy v1.22.0
  namespace  = kubernetes_namespace_v1.monitoring.metadata[0].name
  timeout    = 600
  values = [yamlencode({
    # the chart's default ClusterRole reads every Secret and ConfigMap in the cluster: discovering pods is all this
    # needs (security class 13: a chart's RBAC read, not trusted)
    # (the same rule in both lists: the chart's template can't render an empty clusterRules)
    rbac = {
      rules        = [{ apiGroups = [""], resources = ["pods"], verbs = ["get", "list", "watch"] }]
      clusterRules = [{ apiGroups = [""], resources = ["pods"], verbs = ["get", "list", "watch"] }]
    }
    controller     = { tolerations = [{ operator = "Exists" }] } # every node, the control plane's too
    configReloader = { enabled = false }                         # one image less; a config change rolls the pods (the chart's checksum)
    alloy = {
      mounts    = { varlog = true }
      resources = { requests = { cpu = "20m", memory = "128Mi" }, limits = { memory = "512Mi" } } # measured: ~220Mi on a worker
      configMap = { content = <<-EOT
        // this node's pods (HOSTNAME is the node's name in the chart's DaemonSet)
        discovery.kubernetes "pods" {
          role = "pod"
          selectors {
            role  = "pod"
            field = "spec.nodeName=" + sys.env("HOSTNAME")
          }
        }
        discovery.relabel "pods" {
          targets = discovery.kubernetes.pods.targets
          rule {
            source_labels = ["__meta_kubernetes_namespace"]
            target_label  = "namespace"
          }
          rule {
            source_labels = ["__meta_kubernetes_pod_name"]
            target_label  = "pod"
          }
          rule {
            source_labels = ["__meta_kubernetes_pod_container_name"]
            target_label  = "container"
          }
          rule {
            source_labels = ["__meta_kubernetes_pod_label_app_kubernetes_io_name", "__meta_kubernetes_pod_label_app"]
            regex         = "^;*([^;]+).*$"
            target_label  = "app"
          }
          rule { // the kubelet's files: /var/log/pods/<ns>_<pod>_<uid>/<container>/<n>.log
            source_labels = ["__meta_kubernetes_pod_uid", "__meta_kubernetes_pod_container_name"]
            separator     = "/"
            target_label  = "__path__"
            replacement   = "/var/log/pods/*$1/*.log"
          }
        }
        local.file_match "pods" {
          path_targets = discovery.relabel.pods.output
        }
        loki.source.file "pods" {
          targets    = local.file_match.pods.targets
          forward_to = [loki.process.pods.receiver]
        }
        loki.process "pods" {
          stage.cri {}
          forward_to = [loki.write.default.receiver]
        }
        loki.write "default" {
          endpoint {
            url = "http://loki:3100/loki/api/v1/push"
          }
        }
      EOT
      }
    }
  })]
  depends_on = [helm_release.loki]
}
