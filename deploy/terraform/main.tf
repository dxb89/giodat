# The platform layer: the namespace, the credentials and the ingress controller. The app itself stays in Kustomize
# (deploy/k8s), applied below as is: one description of it, not a second copy in HCL (DESIGN_LOG 32).

locals {
  namespace = "giodat"
  # Postgres URLs are built here so the password lives in one variable
  postgres_owner_url = "postgresql://postgres:${var.postgres_password}@postgres:5432/search"
  app_db_url         = "postgresql://giodat:${var.app_db_password}@postgres:5432/search"
}

resource "kubernetes_namespace_v1" "giodat" {
  metadata { name = local.namespace }
}

# The same Secrets deploy/k8s/base/secrets.yaml has with compose's dev values (the kind overlay deletes those):
# one per job to do (invariant 7b).
resource "kubernetes_secret_v1" "postgres_owner" {
  metadata {
    name      = "postgres-owner"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { password = var.postgres_password, url = local.postgres_owner_url }
}

resource "kubernetes_secret_v1" "app_db" {
  metadata {
    name      = "app-db"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { password = var.app_db_password, url = local.app_db_url }
}

resource "kubernetes_secret_v1" "api_auth" {
  metadata {
    name      = "api-auth"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { jwt-secret = var.jwt_secret }
}

resource "kubernetes_secret_v1" "web_auth" {
  for_each = { "web-auth" = "web", "admin-web-auth" = "admin_web", "operator-web-auth" = "operator_web" }
  metadata {
    name      = each.key
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { auth-secret = var.web_auth_secrets[each.value] }
}

# The storage identities: who may do what comes from the committed seaweedfs/s3.json (compose's file, one source of
# truth for the permissions); each secret key from TF_VAR_storage_secret_keys. The access keys are ids, not secrets.
locals {
  s3_identities = jsondecode(file("${path.module}/../../seaweedfs/s3.json")).identities
  s3_names      = [for i in local.s3_identities : i.name]
  s3_access_key = { for i in local.s3_identities : i.name => i.credentials[0].accessKey }
}

resource "kubernetes_secret_v1" "storage_identities" {
  metadata {
    name      = "seaweedfs-identities"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = {
    "s3.json" = jsonencode({ identities = [for i in local.s3_identities : merge(i, {
      credentials = [{ accessKey = local.s3_access_key[i.name], secretKey = var.storage_secret_keys[i.name] }]
    })] })
  }
  lifecycle {
    precondition {
      condition     = toset(keys(var.storage_secret_keys)) == toset(local.s3_names)
      error_message = "storage_secret_keys: one key per identity in seaweedfs/s3.json, no more."
    }
  }
}

# each service's own key pair, as the base names them (s3-<identity>)
resource "kubernetes_secret_v1" "storage_keys" {
  for_each = toset(local.s3_names)
  metadata {
    name      = "s3-${each.key}"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data       = { access-key = local.s3_access_key[each.key], secret-key = var.storage_secret_keys[each.key] }
  depends_on = [kubernetes_secret_v1.storage_identities] # its precondition checks the keys first
}

# The ingress controller: Traefik from its official chart (ingress-nginx, minikube's add-on, was retired upstream in
# March 2026). It reads our Ingress (deploy/k8s/base/ingress.yaml) unchanged but for the class. Its NodePort 30080
# is kind.yaml's port mapping: http://<host>.giodat.test:8088 from this machine.
resource "helm_release" "traefik" {
  name             = "traefik"
  repository       = "https://traefik.github.io/charts"
  chart            = "traefik"
  version          = "42.3.2"
  namespace        = "traefik"
  create_namespace = true
  values = [yamlencode({
    service      = { spec = { type = "NodePort" } }
    ports        = { web = { nodePort = 30080 }, websecure = { expose = { default = false } } }
    ingressClass = { enabled = true, isDefaultClass = false, name = "traefik" }
  })]
}

# The app: deploy/k8s/overlays/kind (the base, minus what this layer owns). The generators read the repo's own config
# files outside that directory, hence the load restrictor (the same flag as `kubectl kustomize` in deploy/k8s).
data "kustomization_build" "app" {
  path = "${path.module}/../k8s/overlays/kind"
  kustomize_options { load_restrictor = "none" }
}

# The provider's documented order: namespaces and CRDs first, then everything, then webhooks. No Secret comes this
# way: Terraform owns them all (tests/unit/test_deploy_config.py), so none shows unmasked in a plan.
locals {
  app = data.kustomization_build.app
}

resource "kustomization_resource" "p0" {
  for_each   = local.app.ids_prio[0]
  manifest   = local.app.manifests[each.value]
  depends_on = [kubernetes_secret_v1.postgres_owner, kubernetes_secret_v1.app_db, kubernetes_secret_v1.api_auth, kubernetes_secret_v1.web_auth, kubernetes_secret_v1.storage_keys]
}

resource "kustomization_resource" "p1" {
  for_each   = local.app.ids_prio[1]
  manifest   = local.app.manifests[each.value]
  depends_on = [kustomization_resource.p0]
}

resource "kustomization_resource" "p2" {
  for_each   = local.app.ids_prio[2]
  manifest   = local.app.manifests[each.value]
  depends_on = [kustomization_resource.p1]
}
