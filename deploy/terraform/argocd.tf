# GitOps on kind (STATUS: kind closer to production, j; DESIGN_LOG): Argo CD deploys the app, the overlay
# deploy/k8s/overlays/kind, from the `lab` branch of the lab's Gitea, as production deploys from its Git. `make kind-up`
# pushes `lab`: this tree's state plus one write-back commit with the image digests (kind-up.sh). Auto-sync with prune
# and self-heal: what runs is what `lab` says, and a manual kubectl change is reverted. Terraform keeps the rest: the
# operators, the secrets and the ConfigMaps it computes, the outside services, and Argo CD itself.
# The UI: `kubectl -n argocd port-forward svc/argocd-server 8090:80`, user admin, password
# `kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d`.

locals {
  app_repo = "http://gitea:8080/bach/giodat.git" # Gitea on kind's network (kind-up.sh connects it)
  in_kind  = "https://kubernetes.default.svc"
  app_kinds = [ # what the overlay renders: a kind not here fails the sync, by design
    { group = "", kind = "ConfigMap" }, { group = "", kind = "Service" }, { group = "", kind = "ServiceAccount" },
    { group = "apps", kind = "Deployment" }, { group = "apps", kind = "StatefulSet" },
    { group = "batch", kind = "CronJob" }, { group = "batch", kind = "Job" },
    { group = "monitoring.coreos.com", kind = "PodMonitor" }, { group = "networking.k8s.io", kind = "Ingress" },
    { group = "networking.k8s.io", kind = "NetworkPolicy" }, { group = "policy", kind = "PodDisruptionBudget" },
    { group = "traefik.io", kind = "Middleware" }, # the edge's limits (overlays/kind/edge-middlewares.yaml)
  ]
}

resource "kubernetes_namespace_v1" "argocd" {
  metadata { name = "argocd" }
}

resource "helm_release" "argocd" {
  name       = "argocd"
  repository = "https://argoproj.github.io/argo-helm"
  chart      = "argo-cd"
  version    = "10.18.0" # Argo CD v3.6.1
  namespace  = kubernetes_namespace_v1.argocd.metadata[0].name
  timeout    = 900
  values = [yamlencode({
    # what the lab doesn't use: SSO into Argo (Dex), notifications, ApplicationSets
    dex            = { enabled = false }
    notifications  = { enabled = false }
    applicationSet = { replicas = 0 }
    configs = {
      cm = {
        "kustomize.buildOptions" = "--load-restrictor LoadRestrictionsNone" # the overlay reads the repo's config files
        "timeout.reconciliation" = "180s"
      }
      params = { "server.insecure" = true } # reached by port-forward only, no Ingress
    }
    # low requests: the workers' CPU requests are ~80% taken (measured 2026-11-18)
    controller = { resources = { requests = { cpu = "50m", memory = "256Mi" }, limits = { memory = "1Gi" } } }
    repoServer = { resources = { requests = { cpu = "50m", memory = "128Mi" }, limits = { memory = "512Mi" } } }
    server     = { resources = { requests = { cpu = "20m", memory = "64Mi" }, limits = { memory = "256Mi" } } }
    redis      = { resources = { requests = { cpu = "10m", memory = "32Mi" }, limits = { memory = "128Mi" } } }
  })]
}

# The project and the app: Argo's own chart (its CRDs exist only once Argo is installed: a kubernetes_manifest would need
# them at plan time, the reason charts/kafka exists)
resource "helm_release" "argocd_app" {
  name       = "giodat-app"
  repository = "https://argoproj.github.io/argo-helm"
  chart      = "argocd-apps"
  version    = "2.0.8"
  namespace  = kubernetes_namespace_v1.argocd.metadata[0].name
  values = [yamlencode({
    projects = { giodat = {
      namespace                  = kubernetes_namespace_v1.argocd.metadata[0].name
      description                = "The app on kind: only its namespaces, only the kinds the overlay renders, nothing cluster-wide"
      sourceRepos                = [local.app_repo]
      destinations               = [{ server = local.in_kind, namespace = "giodat" }, { server = local.in_kind, namespace = "monitoring" }]
      clusterResourceWhitelist   = []
      namespaceResourceWhitelist = local.app_kinds
    } }
    applications = { giodat = {
      namespace = kubernetes_namespace_v1.argocd.metadata[0].name
      project   = "giodat"
      source = {
        repoURL        = local.app_repo
        targetRevision = "lab"
        path           = "deploy/k8s/overlays/kind"
      }
      destination = { server = local.in_kind, namespace = "giodat" }
      syncPolicy = {
        automated   = { prune = true, selfHeal = true }
        syncOptions = ["ApplyOutOfSyncOnly=true"]
        retry       = { limit = 5, backoff = { duration = "10s", factor = 2, maxDuration = "3m" } }
      }
    } }
  })]
  # what the app reads that Terraform makes, there before Argo syncs it
  depends_on = [helm_release.argocd, helm_release.secrets, helm_release.elasticsearch, helm_release.postgres,
    helm_release.kafka, helm_release.valkey, helm_release.monitoring, kubernetes_config_map_v1.llm,
    kubernetes_manifest.llm_keys, kubernetes_config_map_v1.auth, kubernetes_manifest.oidc_clients,
  kubernetes_manifest.edge_issuer]
}
