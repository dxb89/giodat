# Kafka through the Strimzi operator (ADR 35, 41). The kind overlay deletes the base's StatefulSet and its
# `kafka` Service; Terraform makes `kafka` a name for Strimzi's bootstrap Service (below). Every client logs in on 9093 (SCRAM over TLS, its own
# KafkaUser); 9092 is SeaweedFS's alone. Topics are KafkaTopic resources (the overlay drops the init-topics Job).

resource "helm_release" "strimzi_operator" {
  name             = "strimzi"
  repository       = "oci://quay.io/strimzi-helm"
  chart            = "strimzi-kafka-operator"
  version          = "1.3.1"
  namespace        = "strimzi-system"
  create_namespace = true
  values = [yamlencode({
    watchNamespaces = [local.namespace] # it watches only ours
    # every pod it makes passes Pod Security "restricted" (non-root, no privilege escalation, capabilities dropped,
    # RuntimeDefault seccomp): Strimzi's own provider for it
    extraEnvs = [{ name = "STRIMZI_POD_SECURITY_PROVIDER_CLASS", value = "restricted" }]
  })]
}

resource "helm_release" "kafka" {
  name      = "giodat-kafka"
  chart     = "${path.module}/charts/kafka"                   # our cluster's custom resources (Kafka, KafkaNodePool)
  namespace = kubernetes_namespace_v1.giodat.metadata[0].name # its settings: charts/kafka/values.yaml
  # who may do what (ADR 41): kafka/access.json, the one definition (compose's turn is next)
  values = [yamlencode({ for k, v in jsondecode(file("${path.module}/../../kafka/access.json")) : k => v if k != "_" }),
  yamlencode({ chartFiles = local.chart_files["kafka"] })]
  timeout    = 900                             # a first install's ACL hook waits for Kafka and its admin user
  depends_on = [helm_release.strimzi_operator] # its CRDs first
}

# `kafka`, the name every client uses (compose's), for Strimzi's bootstrap Service. Terraform's, not the app's: SeaweedFS
# (seaweedfs.tf) sends its filer's events here and needs the name before Argo CD deploys the app (on a fresh cluster
# the filer crash-looped on "no such host" and its install timed out, 2026-11-18). The overlay deletes the base's.
resource "kubernetes_service_v1" "kafka" {
  metadata {
    name      = "kafka"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  spec {
    type          = "ExternalName"
    external_name = "giodat-kafka-bootstrap.giodat.svc.cluster.local"
  }
}
