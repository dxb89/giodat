# The platform layer: the namespace, the credentials and the ingress controller. The app itself stays in Kustomize
# (deploy/k8s), applied below as is: one description of it, not a second copy in HCL (DESIGN_LOG 32).

locals {
  namespace = "giodat"
  # Postgres URLs are built here so the password lives in one variable
}

resource "kubernetes_namespace_v1" "giodat" {
  metadata {
    name = local.namespace
    # Pod Security "restricted", as managed clusters enforce it (STATUS: kind closer to production, a): a pod that
    # runs as root, escalates, keeps capabilities, lacks seccomp or mounts the host isn't admitted
    labels = {
      "pod-security.kubernetes.io/enforce" = "restricted"
      "pod-security.kubernetes.io/warn"    = "restricted"
      "pod-security.kubernetes.io/audit"   = "restricted"
    }
  }
}

# The storage identities: who may do what comes from the committed seaweedfs/s3.json (compose's file, one source of
# truth for the permissions); each secret key from TF_VAR_storage_secret_keys. The access keys are ids, not secrets.
locals {
  s3_identities = jsondecode(file("${path.module}/../../seaweedfs/s3.json")).identities
  s3_names      = [for i in local.s3_identities : i.name]
  s3_access_key = { for i in local.s3_identities : i.name => i.credentials[0].accessKey }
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
    service = { spec = { type = "NodePort" } }
    # HTTPS only (STATUS: kind closer to production, d): the one port kind maps (kind.yaml: 8088 here) is the TLS
    # entrypoint; plain HTTP isn't exposed (a second mapping, for an HTTP-to-HTTPS redirect, needs a new cluster)
    ports        = { web = { expose = { default = false } }, websecure = { nodePort = 30080, expose = { default = true } } }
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

# the namespace's `default` account (every namespace has one): mounts no API token, for any pod that names no account
# of its own (STATUS: kind closer to production, b; the base gives every workload one)
resource "kubernetes_default_service_account_v1" "giodat" {
  metadata { namespace = kubernetes_namespace_v1.giodat.metadata[0].name }
  automount_service_account_token = false
}

resource "kustomization_resource" "p0" {
  for_each = local.app.ids_prio[0]
  manifest = local.app.manifests[each.value]
  depends_on = [helm_release.secrets, helm_release.elasticsearch, helm_release.postgres, helm_release.kafka, helm_release.valkey,
    helm_release.monitoring,       # the overlay's PodMonitors need its CRDs
    kubernetes_config_map_v1.llm,  # the APIs read it (envFrom, not optional)
    kubernetes_manifest.llm_keys,  # and its key, synced first (llm.tf)
    kubernetes_config_map_v1.auth, # how each app signs people in (auth.tf)
    kubernetes_manifest.oidc_clients,
  kubernetes_manifest.edge_issuer] # the Ingress asks it for its certificate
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
