#!/bin/sh
# The kind lab as the dev stack (`make kind-up`): build the images, push them to the lab's registry (deploy/registry),
# clean the nodes, cap their resources, apply, roll the app (each pod pulls its image).
# Needs OpenBao unsealed and the outside stores up (README "On another computer"); compose stopped (the kernel's key
# quota can't hold both). Terraform asks before applying; AUTO_APPROVE=1 doesn't.
set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
. ~/.config/giodat/openbao/env
. ~/.config/giodat/tfstate/env
[ -f ~/.config/giodat/llm/env ] && . ~/.config/giodat/llm/env   # llm_backend=ollama, if deploy/llm is set up
# the images: the app's, and compose's builds of the web apps (their NEXT_PUBLIC_* are build args) and the adapter
docker build -q -t giodat:dev . >/dev/null
docker compose build -q web admin-web s3-event-adapter
docker tag giodat-dev-web:latest giodat-web:dev
docker tag giodat-dev-admin-web:latest giodat-admin-web:dev
docker tag giodat-dev-s3-event-adapter:latest giodat-adapter:dev
# pushed to the lab's registry (deploy/registry), which the nodes pull from (the overlay's images, kind-registry.sh)
docker compose -f deploy/registry/docker-compose.yml up -d --quiet-pull 2>/dev/null
for i in giodat:dev giodat-web:dev giodat-admin-web:dev giodat-adapter:dev; do
  docker tag "$i" "localhost:5001/$i" && docker push -q "localhost:5001/$i" >/dev/null
done
deploy/terraform/kind-registry.sh   # the nodes' containerd: the lab registries as mirrors (idempotent)
# each node keeps every image it replaced (README step 2): drop those no current image shares, and the build cache
for n in $(kind get nodes --name lab); do docker exec -i "$n" sh -s <<'SH'
ctr -n k8s.io images ls | awk 'NR>1 {print $1, $3}' > /root/imgs
awk '$1 !~ /^(docker\.io\/library\/)?import-/ {print $2}' /root/imgs | sort -u > /root/kept
awk '$1 ~ /^(docker\.io\/library\/)?import-/ {print $2, $1}' /root/imgs | sort | join -v1 - /root/kept \
  | awk '{print $2}' | xargs -r ctr -n k8s.io images rm --sync > /dev/null
SH
done
docker builder prune -f --keep-storage 10GB >/dev/null
deploy/terraform/kind-limits.sh   # 26 GB and 5 CPUs at most, so the host stays responsive (idempotent)
# the network policies name kind's Docker network (the model service and the IdP outside the cluster): Docker
# assigns it, so check it still is what they say
subnet=$(docker network inspect kind -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | tr ' ' '\n' | grep -m1 '\.')
grep -q "cidr: $subnet}" deploy/k8s/overlays/kind/networkpolicies.yaml \
  || { echo "kind's network is $subnet: update its CIDR in deploy/k8s/overlays/kind/networkpolicies.yaml" >&2; exit 1; }
cd deploy/terraform
if [ "${AUTO_APPROVE:-}" = 1 ]; then terraform apply -auto-approve; else terraform apply; fi
# the images keep their tags: restart the app so every pod runs the new ones
k() { kubectl --context kind-lab -n giodat "$@"; }
apps=$(k get deploy -o name | grep -vE "seaweedfs|valkey|jaeger|pooler|entity-operator|kafka-exporter")
k rollout restart $apps >/dev/null
for d in $apps; do k rollout status "$d" --timeout=600s >/dev/null || { echo "$d didn't roll out" >&2; exit 1; }; done
echo "kind is up with this tree's code"
