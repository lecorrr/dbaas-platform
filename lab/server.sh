#!/bin/sh
# Starts Kubernetes on a server of the lab. The arguments go to "k3s server".
set -eu

# A container sees the memory of the whole computer, and Kubernetes would promise all of it to databases. So everything
# above this server's own limit is reserved, and so is what Kubernetes needs for itself.
kubernetes_mib=800
total_mib=$(awk '/^MemTotal:/ {print int($2 / 1024)}' /proc/meminfo)
limit=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
reserved_mib=$((total_mib - limit / 1048576 + kubernetes_mib))

# A server reports every quarter of its lease that it is alive. With the default lease of 40 seconds nobody could tell a
# dead server from a slow one in less than that; lab/k3s.yaml says how long the others wait.
drop_ins=/var/lib/rancher/k3s/agent/etc/kubelet.conf.d
mkdir -p "$drop_ins"
cat >"$drop_ins/50-lab.conf" <<EOT
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
nodeLeaseDurationSeconds: 12
systemReserved:
  memory: ${reserved_mib}Mi
EOT

exec k3s server "$@"
