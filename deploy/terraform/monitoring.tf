# Monitoring on kind (STATUS: the gap against compose), kube-prometheus-stack: the Prometheus Operator, Prometheus,
# Alertmanager, Grafana, kube-state-metrics, node-exporter; metrics-server beside it (kubectl top). What it scrapes in
# the app namespace (with compose's job names) is the overlay's monitoring.yaml; the alert rules are compose's file,
# observability/alerts.yml, loaded as is: one set of rules for both (test_deploy_config.py checks it).
# The UIs are not routed: `kubectl port-forward` only (deploy/terraform/README.md "Monitoring").

resource "kubernetes_namespace_v1" "monitoring" {
  metadata { name = "monitoring" }
}

# Grafana's admin password, from OpenBao (`grafana`, `admin_password`), never the chart's default. Not through the app
# namespace's store (it serves `giodat` only, and reads all of giodat/*): a store of its own that logs in as a service
# account here, whose OpenBao role reads giodat/grafana and nothing else
resource "vault_policy" "grafana" {
  name   = "giodat-grafana"
  policy = <<-EOT
    path "giodat/data/grafana" { capabilities = ["read"] }
  EOT
}

resource "kubernetes_service_account_v1" "grafana_secrets" {
  metadata {
    name      = "grafana-secrets"
    namespace = kubernetes_namespace_v1.monitoring.metadata[0].name
  }
}

# OpenBao reviews a login's token with that token itself (secrets.tf: disable_local_ca_jwt), so the account that logs
# in may ask for token reviews, as ESO's own does (eso_token_review)
resource "kubernetes_cluster_role_binding_v1" "grafana_secrets_token_review" {
  metadata { name = "grafana-secrets-token-review" }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = "system:auth-delegator"
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.grafana_secrets.metadata[0].name
    namespace = kubernetes_namespace_v1.monitoring.metadata[0].name
  }
}

resource "vault_kubernetes_auth_backend_role" "grafana" {
  backend                          = vault_auth_backend.kubernetes.path
  role_name                        = "giodat-grafana"
  bound_service_account_names      = [kubernetes_service_account_v1.grafana_secrets.metadata[0].name]
  bound_service_account_namespaces = [kubernetes_namespace_v1.monitoring.metadata[0].name]
  token_policies                   = [vault_policy.grafana.name]
  token_ttl                        = 3600
}

resource "kubernetes_config_map_v1" "openbao_ca_monitoring" { # the lab CA's certificate (public), for the store's TLS
  metadata {
    name      = "openbao-ca"
    namespace = kubernetes_namespace_v1.monitoring.metadata[0].name
  }
  data = { "ca.crt" = file(pathexpand(var.openbao_ca_cert)) }
}

resource "kubernetes_manifest" "grafana_store" {
  manifest = {
    apiVersion = "external-secrets.io/v1"
    kind       = "SecretStore"
    metadata   = { name = "openbao-grafana", namespace = kubernetes_namespace_v1.monitoring.metadata[0].name }
    spec = { provider = { vault = {
      server     = "https://openbao:8200"
      path       = "giodat"
      version    = "v2"
      caProvider = { type = "ConfigMap", name = kubernetes_config_map_v1.openbao_ca_monitoring.metadata[0].name, key = "ca.crt" }
      auth = { kubernetes = {
        mountPath         = vault_auth_backend.kubernetes.path
        role              = vault_kubernetes_auth_backend_role.grafana.role_name
        serviceAccountRef = { name = kubernetes_service_account_v1.grafana_secrets.metadata[0].name }
      } }
    } } }
  }
  depends_on = [helm_release.external_secrets]
}

resource "kubernetes_manifest" "grafana_admin" {
  manifest = {
    apiVersion = "external-secrets.io/v1"
    kind       = "ExternalSecret"
    metadata   = { name = "grafana-admin", namespace = kubernetes_namespace_v1.monitoring.metadata[0].name }
    spec = {
      refreshInterval = "1m"
      secretStoreRef  = { kind = "SecretStore", name = kubernetes_manifest.grafana_store.manifest.metadata.name }
      target = { name = "grafana-admin", template = { data = {
      "admin-user" = "admin", "admin-password" = "{{ .password }}" } } }
      data = [{ secretKey = "password", remoteRef = { key = "grafana", property = "admin_password" } }]
    }
  }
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
    alertmanager = {
      alertmanagerSpec = { resources = { requests = { cpu = "10m", memory = "32Mi" }, limits = { memory = "128Mi" } } }
      # every alert by email to the team (the lab: the overlay's Mailpit stands in for the mailbox; production: a real
      # SMTP relay over TLS, and a pager for severity=page). The chart's always-on Watchdog (a dead man's switch for
      # an outside checker) and InfoInhibitor go nowhere.
      config = {
        global = { smtp_smarthost = "mailpit:1025", smtp_from = "alerts@giodat.lab", smtp_require_tls = false }
        route = {
          receiver       = "team-email", group_by = ["alertname", "severity"], group_wait = "30s",
          group_interval = "5m", repeat_interval = "4h"
          routes         = [{ receiver = "null", matchers = ["alertname =~ \"Watchdog|InfoInhibitor\""] }]
        }
        receivers = [
          { name = "null" },
          { name = "team-email", email_configs = [{ to = "ops@giodat.lab", send_resolved = true }] },
        ]
      }
    }
    grafana = {
      # its admin from OpenBao (grafana_admin above), never the chart's default password
      admin         = { existingSecret = "grafana-admin", userKey = "admin-user", passwordKey = "admin-password" }
      testFramework = { enabled = false }
      # the chart's default is a ClusterRole that reads Secrets in every namespace (for its sidecars): a Role here, and
      # the sidecars look in this namespace only (security class 13: a chart's RBAC read, not trusted)
      rbac    = { namespaced = true }
      sidecar = { dashboards = { searchNamespace = null }, datasources = { searchNamespace = null } }
      # every pod's logs (logging.tf), beside the metrics
      additionalDataSources = [{ name = "Loki", type = "loki", url = "http://loki:3100", access = "proxy" }]
    }
    # compose's alert rules, the same file (observability/alerts.yml)
    additionalPrometheusRulesMap = {
      giodat = yamldecode(file("${path.module}/../../observability/alerts.yml"))
    }
  })]
  depends_on = [kubernetes_manifest.grafana_admin]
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
