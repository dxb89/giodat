#!/bin/sh
# Points the kind nodes' containerd at the lab's registries (deploy/registry: the pull-through caches and the lab's
# own), the way kind documents a local registry: containerd reads a hosts.toml per registry from config_path. A mirror
# that's down falls back to the upstream registry (containerd tries the hosts in order). Idempotent: containerd is
# restarted only when something changed (running containers keep running: each has its own shim). make kind-up runs it.
set -eu
mirrors="docker.io https://registry-1.docker.io http://cache-docker-io:5000
quay.io https://quay.io http://cache-quay-io:5000
ghcr.io https://ghcr.io http://cache-ghcr-io:5000
registry.k8s.io https://registry.k8s.io http://cache-registry-k8s-io:5000
localhost:5001 http://kind-registry:5000 http://kind-registry:5000"
for node in $(kind get nodes --name lab); do
  echo "$mirrors" | docker exec -i "$node" sh -c '
    set -eu
    changed=0
    cfg=/etc/containerd/config.toml
    if ! grep -q "config_path = \"/etc/containerd/certs.d\"" "$cfg"; then
      printf "\n[plugins.\"io.containerd.grpc.v1.cri\".registry]\n  config_path = \"/etc/containerd/certs.d\"\n" >> "$cfg"
      changed=1
    fi
    while read -r name upstream mirror; do
      mkdir -p "/etc/containerd/certs.d/$name"
      want=$(printf "server = \"%s\"\n\n[host.\"%s\"]\n  capabilities = [\"pull\", \"resolve\"]\n" "$upstream" "$mirror")
      if [ "$(cat "/etc/containerd/certs.d/$name/hosts.toml" 2>/dev/null)" != "$want" ]; then
        printf "%s\n" "$want" > "/etc/containerd/certs.d/$name/hosts.toml"
        changed=1
      fi
    done
    if [ "$changed" = 1 ]; then
      systemctl restart containerd
      sleep 2
      systemctl is-active --quiet containerd || { echo "$(hostname): containerd did not come back" >&2; exit 1; }
      echo "$(hostname): containerd uses the lab registries"
    fi'
done
