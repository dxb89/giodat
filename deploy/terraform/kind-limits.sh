#!/bin/sh
# Caps the kind lab at 26 GB and 5 CPUs so the host stays responsive (the user, 2026-11-18): each node container gets a
# limit (docker update: live, kept across restarts), and its kubelet is told (systemReserved) so it offers pods only
# what the container may use: Kubernetes refuses or evicts pods before the limit instead of the kernel killing
# processes inside the node. Idempotent; make kind-up runs it. The numbers have one owner: this list.
#   node                memory  cpus
set -eu
limits="lab-control-plane 4 1.5
lab-worker 11 1.75
lab-worker2 11 1.75"
echo "$limits" | while read -r node gb cpus; do
  docker update --memory "${gb}g" --memory-swap "${gb}g" --cpus "$cpus" "$node" >/dev/null
  # the kubelet sees the host (all its memory and CPUs): reserve what the container may not use, plus 0.5 GiB of
  # headroom for the node's own processes (containerd, the kubelet)
  docker exec -i "$node" sh -s "$gb" "$cpus" <<'SH'
set -eu
gb=$1 cpus=$2
host_kib=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
reserve_mib=$(( host_kib / 1024 - gb * 1024 + 512 ))
reserve_m=$(awk -v n="$(nproc)" -v c="$cpus" 'BEGIN { printf "%d", (n - c) * 1000 }')
cfg=/var/lib/kubelet/config.yaml
want="systemReserved: {memory: ${reserve_mib}Mi, cpu: ${reserve_m}m}"
if ! grep -qxF "$want" "$cfg"; then
  sed -i '/^systemReserved:/d' "$cfg"
  echo "$want" >> "$cfg"
  systemctl restart kubelet
  echo "$(hostname): kubelet told ($want)"
fi
SH
done
