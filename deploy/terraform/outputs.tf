output "urls" {
  description = "Through the ingress, HTTPS only (add the names to /etc/hosts as 127.0.0.1, or curl --resolve; trust the lab CA: README)."
  value = {
    api   = "https://api.giodat.test:8088"
    app   = "https://app.giodat.test:8088"
    admin = "https://admin.giodat.test:8088"
  }
}
