# Monitoring on kind (STATUS: the gap against compose), kube-prometheus-stack: the Prometheus Operator, Prometheus,
# Alertmanager, Grafana, kube-state-metrics, node-exporter; metrics-server beside it (kubectl top). What it scrapes in
# the app namespace (with compose's job names) is the overlay's monitoring.yaml; the alert rules are compose's file,
# observability/alerts.yml, loaded as is: one set of rules for both (test_deploy_config.py checks it).
# The UIs are not routed: `kubectl port-forward` only (deploy/terraform/README.md "Monitoring").

resource "kubernetes_namespace_v1" "monitoring" {
  metadata { name = "monitoring" }
}

resource "helm_release" "monitoring" {
  name       = "kps"
  repository = "oci://ghcr.io/prometheus-community/charts"
  chart      = "kube-prometheus-stack"
  version    = "93.2.2" # operator v0.95.2, Prometheus v3.16.0, Alertmanager v0.35.0, Grafana 13.3.1
  namespace  = kubernetes_namespace_v1.monitoring.metadata[0].name
  timeout    = 900
  values = [yamlencode({
    fullnameOverride = "kps"
    # kind runs these on the control plane bound to localhost: their scrapes (and the rules about them) would only
    # ever report "down"
    kubeEtcd              = { enabled = false }
    kubeScheduler         = { enabled = false }
    kubeControllerManager = { enabled = false }
    kubeProxy             = { enabled = false }
    defaultRules = { rules = { etcd = false, kubeSchedulerAlerting = false, kubeSchedulerRecording = false,
    kubeControllerManager = false, kubeProxy = false } }
    # no admission webhook (its certificate job is one more image to pull); the CRDs still validate the resources
    prometheusOperator = { admissionWebhooks = { enabled = false }, tls = { enabled = false } }
    prometheus = { prometheusSpec = {
      retention     = "7d"
      retentionSize = "4GB"
      storageSpec = { volumeClaimTemplate = { spec = {
      accessModes = ["ReadWriteOnce"], resources = { requests = { storage = "5Gi" } } } } }
      # every PodMonitor and rule, not only the chart's own (ours live in the app namespace)
      podMonitorSelectorNilUsesHelmValues     = false
      serviceMonitorSelectorNilUsesHelmValues = false
      ruleSelectorNilUsesHelmValues           = false
      resources                               = { requests = { cpu = "100m", memory = "400Mi" }, limits = { memory = "1500Mi" } }
    } }
    alertmanager = { alertmanagerSpec = { resources = { requests = { cpu = "10m", memory = "32Mi" }, limits = { memory = "128Mi" } } } }
    # Grafana's admin from OpenBao (charts/secrets: grafana-admin), never the chart's default password
    grafana = {
      admin         = { existingSecret = "grafana-admin", userKey = "admin-user", passwordKey = "admin-password" }
      testFramework = { enabled = false }
    }
    # compose's alert rules, the same file (observability/alerts.yml)
    additionalPrometheusRulesMap = {
      giodat = yamldecode(file("${path.module}/../../observability/alerts.yml"))
    }
  })]
  depends_on = [helm_release.secrets]
}

resource "helm_release" "metrics_server" {
  name       = "metrics-server"
  repository = "https://kubernetes-sigs.github.io/metrics-server/"
  chart      = "metrics-server"
  version    = "3.14.0" # metrics-server 0.9.0
  namespace  = "kube-system"
  timeout    = 600
  # kind's kubelets serve self-signed certificates: the lab only (a real cluster's kubelet certs are signed)
  values = [yamlencode({ args = ["--kubelet-insecure-tls"] })]
}
