variable "kubeconfig" {
  type    = string
  default = "~/.kube/config"
}

variable "kube_context" {
  type    = string
  default = "kind-lab"
}


variable "llm_backend" {
  description = <<-EOT
    What answers "ask" (DESIGN_LOG 55): extractive (quotes the passages, no model), anthropic (Claude's API; put the key
    in OpenBao first: giodat/llm, anthropic_api_key) or ollama (the lab's model service outside the cluster, deploy/llm;
    its setup.sh makes the key).
  EOT
  type        = string
  default     = "extractive"
  validation {
    condition     = contains(["extractive", "anthropic", "ollama"], var.llm_backend)
    error_message = "llm_backend: extractive, anthropic or ollama."
  }
}

variable "llm_ca_cert" {
  description = "The model service's CA certificate (deploy/llm/setup.sh makes it): the APIs check its TLS against it."
  type        = string
  default     = "~/.config/giodat/llm/tls/ca.crt"
}

variable "sso" {
  description = <<-EOT
    Sign-in through the identity provider outside the cluster (deploy/oidc, DESIGN_LOG 57) instead of the dev login.
    The stack tests sign in with the dev login: they need false. `deploy/terraform/kind-oidc-refresh-check.sh` needs true.
  EOT
  type        = bool
  default     = false
}

variable "pg_backup_generation" {
  description = <<-EOT
    The Postgres cluster's generation in the backups store: it archives as giodat-pg-<this> (postgres.tf). Bump it
    whenever the cluster is built fresh or restored from backups: Barman refuses to write into another cluster's
    history ("Expected empty archive"; PostgresWalArchivingFailing fires). The old generations stay restorable.
    Generation 1 (until 2026-11-18) archived as plain giodat-pg.
  EOT
  type        = number
  default     = 2
}
