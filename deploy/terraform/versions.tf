terraform {
  required_version = ">= 1.9"
  required_providers {
    kubernetes    = { source = "hashicorp/kubernetes", version = "~> 3.5" }
    helm          = { source = "hashicorp/helm", version = "~> 3.3" }
    kustomization = { source = "kbst/kustomization", version = "~> 0.9.8" } # applies our Kustomize app as is
  }
}

# All three talk to the kind cluster (kind.yaml); in production these would point at the cloud cluster an infra
# layer made (EKS etc.): only this block changes.
provider "kubernetes" {
  config_path    = var.kubeconfig
  config_context = var.kube_context
}

provider "helm" {
  kubernetes = {
    config_path    = var.kubeconfig
    config_context = var.kube_context
  }
}

provider "kustomization" {
  kubeconfig_path = var.kubeconfig
  context         = var.kube_context
}
