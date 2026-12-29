#!/bin/sh
# The first process of a server of the lab: starts Kubernetes and keeps it running. The arguments go to "k3s server".
set -eu

# A container sees the memory of the whole computer, and Kubernetes would promise all of it to databases. So everything
# above this server's own limit is reserved, and so is what Kubernetes needs for itself.
kubernetes_mib=800
total_mib=$(awk '/^MemTotal:/ {print int($2 / 1024)}' /proc/meminfo)
limit=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
reserved_mib=$((total_mib - limit / 1048576 + kubernetes_mib))

# It sees the whole disk, too. If that is 85% full, whatever fills it, Kubernetes would delete all images that nobody
# uses just now, and at 95% it would end databases. "make up" looks whether there is room, and here nobody clears up.
#
# A server reports every quarter of its lease that it is alive. With the default lease of 40 seconds nobody could tell a
# dead server from a slow one in less than that; lab/k3s.yaml says how long the others wait.
#
# Before Kubernetes starts a process again that has ended several times, it waits longer each time, up to five minutes.
# CloudNativePG restarts an old primary at every planned move, and that counts, too. These servers run nothing but
# databases, and those should come back. The setting has to be switched on, and no longer from Kubernetes 1.35 on.
drop_ins=/var/lib/rancher/k3s/agent/etc/kubelet.conf.d
mkdir -p "$drop_ins"
cat >"$drop_ins/50-lab.conf" <<EOT
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
nodeLeaseDurationSeconds: 12
featureGates: {KubeletCrashLoopBackOffMax: true}
crashLoopBackOff: {maxContainerRestartPeriod: 10s}
imageGCHighThresholdPercent: 100
evictionHard: {imagefs.available: "0%", nodefs.available: "0%"}
systemReserved:
  memory: ${reserved_mib}Mi
EOT

# The first process of a container has to leave the root of its control groups, or nobody can limit anything below it.
# Kubernetes does this itself when it is the first process. (From moby's hack/dind.)
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  mkdir -p /sys/fs/cgroup/init
  xargs -rn1 </sys/fs/cgroup/cgroup.procs >/sys/fs/cgroup/init/cgroup.procs || true
  sed -e 's/ / +/g' -e 's/^/+/' </sys/fs/cgroup/cgroup.controllers >/sys/fs/cgroup/cgroup.subtree_control
fi

# On a real server systemd does this. Kubernetes ends when the others have not heard from it for some seconds, and is
# started again, while the databases beside it go on running. That is the dangerous case, so the lab has to have it.
trap 'kill "$kubernetes"; wait "$kubernetes"; exit' TERM
while true; do
  k3s server "$@" &
  kubernetes=$!
  wait "$kubernetes" || true
  sleep 1
done
