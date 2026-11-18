# Elasticsearch through the ECK operator, with security on (DESIGN_LOG 33): users and passwords, one user per job
# with only the rights it needs (invariant 7b). The base's own Elasticsearch (security off) is deleted by the kind
# overlay, whose `elasticsearch` Service now points at this cluster, so ES_URL and the init Job stay as they are.

resource "helm_release" "eck_operator" {
  name             = "eck-operator"
  repository       = "https://helm.elastic.co"
  chart            = "eck-operator"
  version          = "3.5.0"
  namespace        = "elastic-system"
  create_namespace = true
  values           = [yamlencode({ managedNamespaces = [local.namespace] })] # it watches only ours
}

locals {
  # es/roles.json: what each user may do on the chunk indices (chunks-vN and the `chunks` alias), the one definition
  # compose's init-es uses too. All read the mapping (EmbeddingCheck: the model) and cluster health (readiness); the
  # *_by_query calls refresh the index first (ElasticIndex._by_query), which takes `maintenance`.
  es_roles = jsondecode(file("${path.module}/../../es/roles.json"))
  es_users = toset([for role in keys(local.es_roles) : trimprefix(role, "giodat_")]) # search, index, acl, ...
}

resource "kubernetes_secret_v1" "es_roles" {
  metadata {
    name      = "es-roles"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = {
    "roles.yml" = yamlencode(local.es_roles)
  }
}

resource "helm_release" "elasticsearch" {
  name       = "giodat"
  repository = "https://helm.elastic.co"
  chart      = "eck-elasticsearch"
  version    = "0.20.0"
  namespace  = kubernetes_namespace_v1.giodat.metadata[0].name
  values = [yamlencode({
    fullnameOverride = "giodat" # the cluster's name (else "<release>-eck-elasticsearch"): pods giodat-es-default-0,
    # label elasticsearch.k8s.elastic.co/cluster-name=giodat, which the overlay's `elasticsearch` Service selects
    version = "8.15.0" # the image the base used, already loaded into kind
    # TLS on HTTP from ECK's own CA (giodat-es-http-certs-public: the pods trust it, ES_CA_CERT), valid for our
    # `elasticsearch` Service as well as ECK's names; transport between nodes is always TLS
    http = { tls = { selfSignedCertificate = { subjectAltNames = [
      { dns = "elasticsearch" }, { dns = "elasticsearch.giodat.svc" }, { dns = "elasticsearch.giodat.svc.cluster.local" },
    ] } } }
    auth = {
      roles     = [{ secretName = kubernetes_secret_v1.es_roles.metadata[0].name }]
      fileRealm = [for u in sort(tolist(local.es_users)) : { secretName = "es-user-${u}" }] # made by ESO (charts/secrets)
    }
    nodeSets = [{
      name  = "default"
      count = 1 # three were tried (STATUS k, DESIGN_LOG 60): this machine's 6 CPUs can't run them with the stack tests
      config = {
        "node.store.allow_mmap" = false # else ES needs vm.max_map_count raised on the host (a sudo step)
        # kind's nodes see the host's whole disk, shared with everything else: watermarks in free space (no shard
        # placed below 10 GB free, moved away below 6 GB, writes blocked below 3 GB), not the default percentages of
        # it, which refused the index's replica with 26 GB free (2026-11-18). Production: its own disks, the defaults
        "cluster.routing.allocation.disk.watermark.low"         = "10gb"
        "cluster.routing.allocation.disk.watermark.high"        = "6gb"
        "cluster.routing.allocation.disk.watermark.flood_stage" = "3gb"
      }
      podTemplate = { spec = {
        securityContext = { seccompProfile = { type = "RuntimeDefault" } }
        containers = [{
          name      = "elasticsearch"
          env       = [{ name = "ES_JAVA_OPTS", value = "-Xms1g -Xmx1g" }]
          resources = { requests = { cpu = "200m", memory = "1536Mi" }, limits = { memory = "2Gi" } }
        }]
      } }
      volumeClaimTemplates = [{
        metadata = { name = "elasticsearch-data" } # ECK's name for the data volume
        spec     = { accessModes = ["ReadWriteOnce"], resources = { requests = { storage = "4Gi" } } }
      }]
    }]
  })]
  depends_on = [helm_release.eck_operator, helm_release.secrets] # its CRDs, the users' Secrets first
}
