# The credentials (DESIGN_LOG 42): OpenBao holds the values, outside the cluster (deploy/openbao); the External Secrets
# Operator copies them into Kubernetes Secrets; Reloader restarts the pods whose Secret changed. Terraform sets up the
# plumbing and never holds a value: what the Secrets are made of is in charts/secrets (one ExternalSecret each).

variable "openbao_ca_cert" {
  description = "The lab CA's certificate (deploy/openbao/setup.sh makes it): ESO checks OpenBao's TLS against it."
  type        = string
  default     = "~/.config/giodat/openbao/tls/ca.crt"
}

provider "vault" {} # OpenBao speaks Vault's API; VAULT_ADDR / VAULT_CACERT / VAULT_TOKEN from ~/.config/giodat/openbao/env

locals {
  kubeconfig  = yamldecode(file(pathexpand(var.kubeconfig)))
  kube_server = [for c in local.kubeconfig.clusters : c.cluster if c.name == var.kube_context][0]
}

# ---- in OpenBao
resource "vault_mount" "giodat" {
  path        = "giodat"
  type        = "kv"
  options     = { version = "2" } # versioned: every change is a new version, old ones readable and restorable
  description = "Giodat's credentials (the kind lab)"
}

resource "vault_policy" "eso" {
  name   = "giodat-eso"
  policy = <<-EOT
    # the External Secrets Operator reads the credentials; it can't write or list anything else
    path "giodat/data/*" { capabilities = ["read"] }
  EOT
}

resource "vault_auth_backend" "kubernetes" {
  type = "kubernetes"
  path = "kubernetes"
}

resource "vault_kubernetes_auth_backend_config" "kind" {
  backend = vault_auth_backend.kubernetes.path
  # the API server as OpenBao reaches it on kind's Docker network; OpenBao checks a login's service-account token there
  kubernetes_host      = "https://${var.kube_context == "kind-lab" ? "lab-control-plane" : "kubernetes"}:6443"
  kubernetes_ca_cert   = base64decode(local.kube_server["certificate-authority-data"])
  disable_local_ca_jwt = true # OpenBao runs outside the cluster: it reviews tokens with the caller's own token
}

resource "vault_kubernetes_auth_backend_role" "eso" {
  backend                          = vault_auth_backend.kubernetes.path
  role_name                        = "giodat-eso"
  bound_service_account_names      = ["external-secrets"]
  bound_service_account_namespaces = ["external-secrets"]
  token_policies                   = [vault_policy.eso.name]
  token_ttl                        = 3600
}

# ---- in the cluster
resource "helm_release" "external_secrets" {
  name             = "external-secrets"
  repository       = "https://charts.external-secrets.io"
  chart            = "external-secrets"
  version          = "2.15.0"
  namespace        = "external-secrets"
  create_namespace = true
}

# OpenBao reviews ESO's token with ESO's own token: that needs the TokenReview right
resource "kubernetes_cluster_role_binding_v1" "eso_token_review" {
  metadata { name = "external-secrets-token-review" }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = "system:auth-delegator"
  }
  subject {
    kind      = "ServiceAccount"
    name      = "external-secrets"
    namespace = helm_release.external_secrets.namespace
  }
}

resource "kubernetes_config_map_v1" "openbao_ca" {
  metadata {
    name      = "openbao-ca"
    namespace = helm_release.external_secrets.namespace
  }
  data = { "ca.crt" = file(pathexpand(var.openbao_ca_cert)) } # a CA certificate: public, not a secret
}

resource "helm_release" "reloader" {
  name             = "reloader"
  repository       = "https://stakater.github.io/stakater-charts"
  chart            = "reloader"
  version          = "2.2.19" # Reloader v1.4.23
  namespace        = "reloader"
  create_namespace = true
  # watch every namespace the selector picks (only ours): watchGlobally=false would mean Reloader's own namespace only
  values = [yamlencode({ reloader = { watchGlobally = true, namespaceSelector = "kubernetes.io/metadata.name=${local.namespace}" } })]
}

# Which Secret is made of what: charts/secrets renders a ClusterSecretStore and one ExternalSecret per Secret
resource "helm_release" "secrets" {
  name      = "giodat-secrets"
  chart     = "${path.module}/charts/secrets"
  namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  values = [yamlencode({
    store = { server = "https://openbao:8200", role = vault_kubernetes_auth_backend_role.eso.role_name,
    caNamespace = kubernetes_config_map_v1.openbao_ca.metadata[0].namespace, caName = kubernetes_config_map_v1.openbao_ca.metadata[0].name }
    # storage: who may do what (s3.json) plus each identity's access key; the secret keys come from OpenBao
    # (the Postgres backups' identity lives at the store outside the cluster: deploy/pgbackups, DESIGN_LOG 51)
    identities    = [for i in local.s3_identities : { name = i.name, accessKey = local.s3_access_key[i.name], actions = i.actions }]
    appIdentities = local.s3_names # the ones with an s3-<name> Secret
    esUsers       = sort(tolist(local.es_users))
  })]
  depends_on = [helm_release.external_secrets, kubernetes_cluster_role_binding_v1.eso_token_review,
    vault_kubernetes_auth_backend_role.eso, vault_kubernetes_auth_backend_config.kind,
  kubernetes_namespace_v1.monitoring] # grafana-admin lives there
}

# Handed over to ESO (charts/secrets): Terraform forgets them without deleting them; ESO takes the live Secrets over
removed {
  from = kubernetes_secret_v1.postgres_owner
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.app_db
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.api_auth
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.web_auth
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.storage_identities
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.storage_keys
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.postgres_superuser
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.postgres_backup
  lifecycle { destroy = false }
}

removed {
  from = kubernetes_secret_v1.es_user
  lifecycle { destroy = false }
}
