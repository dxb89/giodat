# Kafka through the Strimzi operator (DESIGN_LOG 35). The kind overlay deletes the base's StatefulSet and makes its
# `kafka` Service a name for Strimzi's bootstrap Service, so KAFKA_BOOTSTRAP stays `kafka:9092`; the init-topics Job
# creates the topics as before.

resource "helm_release" "strimzi_operator" {
  name             = "strimzi"
  repository       = "oci://quay.io/strimzi-helm"
  chart            = "strimzi-kafka-operator"
  version          = "1.3.1"
  namespace        = "strimzi-system"
  create_namespace = true
  values           = [yamlencode({ watchNamespaces = [local.namespace] })] # it watches only ours
}

resource "helm_release" "kafka" {
  name       = "giodat-kafka"
  chart      = "${path.module}/charts/kafka"                   # our cluster's custom resources (Kafka, KafkaNodePool)
  namespace  = kubernetes_namespace_v1.giodat.metadata[0].name # its settings: charts/kafka/values.yaml
  depends_on = [helm_release.strimzi_operator]                 # its CRDs first
}
