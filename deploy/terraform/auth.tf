# How each app signs people in on kind (DESIGN_LOG 57): the dev login (var.sso = false: the stack tests), or the
# identity provider outside the cluster (deploy/oidc), as production does. One ConfigMap per app, read by its
# Deployment (the overlay removes the base's own values for these settings). The tenant/operator split (invariant 11)
# holds either way: api, web and admin-web trust the customers' issuer, api-internal and operator-web only the staff one.
locals {
  idp = "http://oidc.localhost:8090"
  # who trusts which issuer at the IdP (invariant 11): the customers' (default) or the company's (staff)
  issuer_of = { api = "default", web = "default", admin-web = "default", api-internal = "staff", operator-web = "staff" }
  client_of = { web = "giodat-web", admin-web = "giodat-admin", operator-web = "giodat-operator" }
  sso = merge(
    { for app in ["api", "api-internal"] : app => merge(
      { JWT_JWKS_URL = "${local.idp}/${local.issuer_of[app]}/jwks", JWT_ALGORITHMS = "RS256",
      JWT_ISSUER = "${local.idp}/${local.issuer_of[app]}" },
    local.issuer_of[app] == "staff" ? { JWT_SUBJECT_PREFIX = "staff-" } : {}) }, # staff and customer ids apart
    { for app, client in local.client_of : app => {
  OIDC_ISSUER = "${local.idp}/${local.issuer_of[app]}", OIDC_CLIENT_ID = client, ALLOW_DEV_LOGIN = "false" } })
  dev = merge(
    { for app in ["api", "api-internal"] : app => { JWT_ALGORITHMS = "HS256", JWT_ISSUER = "giodat-dev" } },
  { for app in keys(local.client_of) : app => { ALLOW_DEV_LOGIN = "true", DEV_LOGIN_IN_PRODUCTION_BUILD = "true" } })
  auth = var.sso ? local.sso : local.dev
}

resource "kubernetes_config_map_v1" "auth" {
  for_each = local.auth
  metadata {
    name      = "auth-${each.key}"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = each.value
  # switching sso on: the client secrets synced first, then the settings (Reloader restarts the web apps on this
  # change, not when a Secret appears: an app restarted before it would run without its secret)
  depends_on = [kubernetes_manifest.oidc_clients]
}

# each web app's client secret at the IdP, from OpenBao (oidc: web, admin_web, operator_web); only with sso
resource "kubernetes_manifest" "oidc_clients" {
  count = var.sso ? 1 : 0
  manifest = {
    apiVersion = "external-secrets.io/v1"
    kind       = "ExternalSecret"
    metadata   = { name = "oidc-clients", namespace = kubernetes_namespace_v1.giodat.metadata[0].name }
    spec = {
      refreshInterval = "1m"
      secretStoreRef  = { kind = "ClusterSecretStore", name = "openbao" }
      target          = { name = "oidc-clients" }
      data = [for app in ["web", "admin_web", "operator_web"] :
      { secretKey = app, remoteRef = { key = "oidc", property = app } }]
    }
  }
  wait {
    condition {
      type   = "Ready"
      status = "True"
    }
  }
  depends_on = [helm_release.secrets]
}
