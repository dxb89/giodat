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
