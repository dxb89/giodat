# The platform layer: the namespace, the credentials and the ingress controller. The app itself stays in Kustomize
# (deploy/k8s), applied below as is: one description of it, not a second copy in HCL (ADR 32).

locals {
  namespace = "giodat"
  # our local charts' files, hashed into their releases' values (`chartFiles`): the helm provider compares a local
  # chart's version, not its files, so a template change alone wasn't applied (a deploy stalled on a missing Secret,
  # 2026-11-24). A changed hash is a changed value: Helm upgrades the release.
  local_charts = [for f in fileset("${path.module}/charts", "*/Chart.yaml") : dirname(f)]
  chart_files = { for c in local.local_charts : c => sha256(join("", [
    for f in sort(fileset("${path.module}/charts/${c}", "**")) : "${f}:${filesha256("${path.module}/charts/${c}/${f}")}"
  ])) }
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
    # the Ingress's status says where it's reached (a cloud load balancer writes its address there): Argo CD counts an
    # Ingress without one as never ready. A NodePort Service has none to publish: this machine's, which kind maps
    providers = { kubernetesIngress = { publishedService = { enabled = false }, ingressEndpoint = { ip = "127.0.0.1" } } }
    # its requests counted, those the edge refuses itself among them (429 per address, 503 in flight: ADR 61), scraped
    # by kind's Prometheus: EdgeRefusingRequests (observability/alerts.yml; audit 2026-11-19, finding 1)
    metrics = { prometheus = { service = { enabled = true }, serviceMonitor = { enabled = true } } }
  })]
  depends_on = [helm_release.monitoring] # the ServiceMonitor type is kube-prometheus-stack's
}

# the namespace's `default` account (every namespace has one): mounts no API token, for any pod that names no account
# of its own (STATUS: kind closer to production, b; the base gives every workload one)
resource "kubernetes_default_service_account_v1" "giodat" {
  metadata { namespace = kubernetes_namespace_v1.giodat.metadata[0].name }
  automount_service_account_token = false
}

# The app itself: Argo CD's (argocd.tf), from the overlay in Git
