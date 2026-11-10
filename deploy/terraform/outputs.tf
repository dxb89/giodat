output "urls" {
  description = "Through the ingress (add the names to /etc/hosts as 127.0.0.1, or curl with a Host header)."
  value = {
    api   = "http://api.giodat.test:8088"
    app   = "http://app.giodat.test:8088"
    admin = "http://admin.giodat.test:8088"
  }
}
