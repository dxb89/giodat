#!/bin/sh
# On the machine that hosts the CI runner VM (VirtualBox): one job per boot, every boot from the clean snapshot, so a
# pull request's job never sees what the previous one left (deploy/ci-runner/README.md).
#   deploy/ci-runner/runner-loop.sh <vm name> [snapshot name]      e.g. runner-loop.sh giodat-ci clean
set -eu
vm=${1:?usage: runner-loop.sh <vm name> [snapshot]}
snapshot=${2:-clean}

state() { VBoxManage showvminfo "$vm" --machinereadable | sed -n 's/^VMState="\(.*\)"$/\1/p'; }

while :; do
  if [ "$(state)" != poweroff ]; then
    VBoxManage controlvm "$vm" poweroff >/dev/null 2>&1 || true   # a previous job's VM, hung or interrupted
  fi
  VBoxManage snapshot "$vm" restore "$snapshot"                    # back to clean: tools, no job's leftovers
  VBoxManage startvm "$vm" --type headless
  # the VM registers for one job, runs it, and powers itself off (ci-runner.service); 2 h at most
  waited=0
  while [ "$(state)" = running ] && [ "$waited" -lt 7200 ]; do sleep 15; waited=$((waited + 15)); done
  [ "$waited" -lt 7200 ] || echo "$(date -Is) $vm: job ran past 2 h, reset" >&2
  sleep 5
done
