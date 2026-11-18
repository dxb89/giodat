# HTTPS at the edge (STATUS: kind closer to production, d): cert-manager (installed for CNPG) issues the Ingress's
# certificate from a lab CA and renews it, as production's would from a public CA. A self-signed root makes the CA
# once; the giodat-edge ClusterIssuer signs with it. The CA's certificate is what clients trust
# (`kubectl -n cert-manager get secret giodat-edge-ca -o jsonpath='{.data.ca\.crt}' | base64 -d`).
resource "kubernetes_manifest" "edge_root" {
  manifest = {
    apiVersion = "cert-manager.io/v1"
    kind       = "ClusterIssuer"
    metadata   = { name = "giodat-edge-root" }
    spec       = { selfSigned = {} }
  }
  depends_on = [helm_release.cert_manager]
}

resource "kubernetes_manifest" "edge_ca" {
  manifest = {
    apiVersion = "cert-manager.io/v1"
    kind       = "Certificate"
    metadata   = { name = "giodat-edge-ca", namespace = helm_release.cert_manager.namespace }
    spec = {
      isCA       = true
      commonName = "giodat lab edge CA"
      secretName = "giodat-edge-ca"
      duration   = "87600h" # 10 years: the lab's; the certificates it signs are short-lived and renewed
      privateKey = { algorithm = "ECDSA", size = 256 }
      issuerRef  = { kind = "ClusterIssuer", name = kubernetes_manifest.edge_root.manifest.metadata.name }
    }
  }
}

resource "kubernetes_manifest" "edge_issuer" {
  manifest = {
    apiVersion = "cert-manager.io/v1"
    kind       = "ClusterIssuer"
    metadata   = { name = "giodat-edge" }
    spec       = { ca = { secretName = kubernetes_manifest.edge_ca.manifest.spec.secretName } }
  }
}
