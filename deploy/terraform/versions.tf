terraform {
  required_version = ">= 1.11" # use_lockfile below
  # The state lives in a versioned S3 bucket outside the cluster (deploy/tfstate, DESIGN_LOG 43), locked by a lock
  # file in the bucket (S3 conditional writes; no DynamoDB). Credentials and the CA come from the environment:
  # `. ~/.config/giodat/tfstate/env`. In production: the cloud's bucket, its endpoint the default.
  backend "s3" {
    bucket                      = "tfstate"
    key                         = "kind-lab/terraform.tfstate"
    region                      = "us-east-1" # SeaweedFS ignores it; the AWS SDK needs one to sign
    endpoints                   = { s3 = "https://127.0.0.1:8433" }
    use_path_style              = true
    use_lockfile                = true
    skip_credentials_validation = true # no AWS STS / IAM / account behind this endpoint
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
  }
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
