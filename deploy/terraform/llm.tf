# What answers "ask" on kind (DESIGN_LOG 55), like a production API's: an outside service called over HTTPS with a key.
# var.llm_backend picks it; the key comes from OpenBao (giodat/llm) and reaches api and api-internal only (7b: the
# overlay gives them llm and llm-keys). With anthropic and no key the APIs refuse to start (Settings); with ollama and
# no key they start and every ask degrades to quoting (the gateway answers 401): put the key in first either way.
locals {
  llm_settings = {
    extractive = {}
    anthropic  = {}
    # deploy/llm: the gateway on kind's network; a small CPU model answers one question at a time (as compose's
    # docker-compose.ollama.yml): one in flight per API process, fewer passages, a longer time budget
    ollama = { OLLAMA_URL = "https://llm:8443", OLLAMA_MODEL = "ministral-3:3b", OLLAMA_CA_CERT = "/etc/llm-ca/ca.crt",
    ASK_MAX_CONCURRENT = "1", ASK_MAX_CHUNKS = "3", LLM_TIMEOUT_S = "90" }
  }
  llm_key = { anthropic = ["ANTHROPIC_API_KEY", "anthropic_api_key"], ollama = ["OLLAMA_API_KEY", "ollama_api_key"] }
}

resource "kubernetes_config_map_v1" "llm" {
  metadata {
    name      = "llm"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = merge({ LLM_BACKEND = var.llm_backend }, local.llm_settings[var.llm_backend])
}

resource "kubernetes_config_map_v1" "llm_ca" { # the model service's CA (public): only with ollama
  count = var.llm_backend == "ollama" ? 1 : 0
  metadata {
    name      = "llm-ca"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = { "ca.crt" = file(pathexpand(var.llm_ca_cert)) }
}

resource "kubernetes_manifest" "llm_keys" { # the chosen backend's key, nothing else
  count = var.llm_backend == "extractive" ? 0 : 1
  manifest = {
    apiVersion = "external-secrets.io/v1"
    kind       = "ExternalSecret"
    metadata   = { name = "llm-keys", namespace = kubernetes_namespace_v1.giodat.metadata[0].name }
    spec = {
      refreshInterval = "1m"
      secretStoreRef  = { kind = "ClusterSecretStore", name = "openbao" }
      target          = { name = "llm-keys" }
      data = [{ secretKey = local.llm_key[var.llm_backend][0],
      remoteRef = { key = "llm", property = local.llm_key[var.llm_backend][1] } }]
    }
  }
  # synced before the APIs roll (main.tf): the Secret is optional to them, and one that appears later restarts nothing
  wait {
    condition {
      type   = "Ready"
      status = "True"
    }
  }
  depends_on = [helm_release.secrets]
}
