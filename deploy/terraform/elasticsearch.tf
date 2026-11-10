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
  # what each user may do on the chunk indices (chunks-vN and the `chunks` alias); every one may read the index
  # metadata (EmbeddingCheck reads the model from the mapping) and, below, cluster health (readiness). The *_by_query calls
  # refresh the index first (ElasticIndex._by_query), which takes `maintenance`.
  es_roles = {
    search  = ["read", "view_index_metadata"]                          # the APIs: search, facets
    index   = ["read", "write", "maintenance", "view_index_metadata"]  # bulk; older versions' chunks out
    acl     = ["read", "index", "maintenance", "view_index_metadata"]  # update_by_query (sharing)
    deleter = ["read", "delete", "maintenance", "view_index_metadata"] # delete_by_query (deletes)
    admin   = ["all"]                                                  # indices, the alias (init, reindex)
  }
}

resource "kubernetes_secret_v1" "es_roles" {
  metadata {
    name      = "es-roles"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  data = {
    "roles.yml" = yamlencode({ for user, privileges in local.es_roles : "giodat_${user}" => {
      cluster = ["monitor"]
      indices = [{ names = ["chunks*"], privileges = privileges }]
    } })
  }
}

# ECK's file realm: one basic-auth Secret per user (username, password, roles); the app pods read the same Secret
resource "kubernetes_secret_v1" "es_user" {
  for_each = local.es_roles
  metadata {
    name      = "es-user-${each.key}"
    namespace = kubernetes_namespace_v1.giodat.metadata[0].name
  }
  type = "kubernetes.io/basic-auth"
  data = { username = "giodat-${each.key}", password = var.es_passwords[each.key], roles = "giodat_${each.key}" }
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
      fileRealm = [for s in kubernetes_secret_v1.es_user : { secretName = s.metadata[0].name }]
    }
    nodeSets = [{
      name  = "default"
      count = 1
      config = {
        "node.store.allow_mmap" = false # else ES needs vm.max_map_count raised on the host (a sudo step)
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
  depends_on = [helm_release.eck_operator] # its CRDs first
}
