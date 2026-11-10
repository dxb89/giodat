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
# one per job to do (invariant 7b). The storage keys stay there: they must match seaweedfs/s3.json.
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

# The provider's documented order: namespaces and CRDs first, then everything, then webhooks. Secrets (s3.json's
# identities, the storage keys) show as sensitive in plans.
locals {
  app      = data.kustomization_build.app
  secret_k = "_/Secret"
}

resource "kustomization_resource" "p0" {
  for_each   = local.app.ids_prio[0]
  manifest   = startswith(each.value, local.secret_k) ? sensitive(local.app.manifests[each.value]) : local.app.manifests[each.value]
  depends_on = [kubernetes_secret_v1.postgres_owner, kubernetes_secret_v1.app_db, kubernetes_secret_v1.api_auth, kubernetes_secret_v1.web_auth]
}

resource "kustomization_resource" "p1" {
  for_each   = local.app.ids_prio[1]
  manifest   = startswith(each.value, local.secret_k) ? sensitive(local.app.manifests[each.value]) : local.app.manifests[each.value]
  depends_on = [kustomization_resource.p0]
}

resource "kustomization_resource" "p2" {
  for_each   = local.app.ids_prio[2]
  manifest   = startswith(each.value, local.secret_k) ? sensitive(local.app.manifests[each.value]) : local.app.manifests[each.value]
  depends_on = [kustomization_resource.p1]
}
