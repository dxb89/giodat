#!/bin/sh
# Caps the kind lab at 26 GB and 5 CPUs so the host stays responsive (the user, 2026-11-18): each node container gets a
# limit (docker update: live, kept across restarts), and its kubelet is told (systemReserved) so it offers pods only
# what the container may use. Kubernetes then won't schedule past it, and caps the pods' cgroup below the container's
# limit: a pod over it is OOM-killed inside that cgroup (and restarted), never the kubelet or containerd. (Its
# memory-pressure eviction still measures the host, so it doesn't fire.) Idempotent; make kind-up runs it. The numbers
# have one owner: this list; a node kind has that isn't in it is an error (it would run uncapped).
#   node                memory (MiB)  cpus
set -eu
limits="lab-control-plane 4096 1.5
lab-worker 11264 1.75
lab-worker2 11264 1.75"
for node in $(kind get nodes --name lab); do
  echo "$limits" | grep -q "^$node " || { echo "$node has no limits here: add it (it would run uncapped)" >&2; exit 1; }
done
echo "$limits" | while read -r node mib cpus; do
  docker update --memory "${mib}m" --memory-swap "${mib}m" --cpus "$cpus" "$node" >/dev/null
  # the kubelet sees the host (all its memory and CPUs): reserve what the container may not use, plus 0.5 GiB of
  # headroom for the node's own processes (containerd, the kubelet)
  docker exec -i "$node" sh -s "$mib" "$cpus" <<'SH'
set -eu
mib=$1 cpus=$2
host_kib=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
reserve_mib=$(( host_kib / 1024 - mib + 512 ))
reserve_m=$(awk -v n="$(nproc)" -v c="$cpus" 'BEGIN { printf "%d", (n - c) * 1000 }')
# a host smaller than the limit can't reserve the difference: say so instead of writing a negative quantity
[ "$reserve_mib" -gt 0 ] && [ "$reserve_m" -ge 0 ] \
  || { echo "$(hostname): the host is too small for ${mib} MiB / ${cpus} CPUs: lower its limits" >&2; exit 1; }
cfg=/var/lib/kubelet/config.yaml
want="systemReserved: {memory: ${reserve_mib}Mi, cpu: ${reserve_m}m}"
if ! grep -qxF "$want" "$cfg"; then
  sed -i '/^systemReserved:/d' "$cfg"
  echo "$want" >> "$cfg"
  systemctl restart kubelet
  sleep 2
  systemctl is-active --quiet kubelet || { echo "$(hostname): the kubelet didn't come back" >&2; exit 1; }
  echo "$(hostname): kubelet told ($want)"
fi
SH
done
