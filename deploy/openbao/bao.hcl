# One node, integrated (raft) storage as in production; TLS from the lab's own CA (setup.sh)
storage "raft" {
  path    = "/openbao/file"
  node_id = "openbao-1"
}

listener "tcp" {
  address       = "0.0.0.0:8200"
  tls_cert_file = "/openbao/tls/server.crt"
  tls_key_file  = "/openbao/tls/server.key"
}

# Every request, logged with values hashed: `docker logs giodat-openbao-openbao-1`. Declared here, not through the
# API: OpenBao refuses API-managed audit devices, so a token holder can't redirect or silence the log
audit "file" "stdout" {
  options {
    file_path = "stdout"
  }
}

api_addr      = "https://openbao:8200"
cluster_addr  = "https://openbao:8201"
disable_mlock = true   # raft storage in a container; production runs it with mlock or on encrypted swapless hosts
ui            = false
