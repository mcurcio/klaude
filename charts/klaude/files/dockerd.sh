#!/bin/sh
# The chart's Docker sidecar (docker.enabled): dockerd for the sessions, in the official docker:dind image. The chart runs
# it as `sh -c <this file>`, as root in a privileged container.
#
#   /dev/klaude-docker     with docker.storage.volumeMode Block only: Docker's disk, formatted by the docker-disk container
#   /var/lib/docker        Docker's data: that disk, mounted here, or a volume
#   /run/klaude-docker     shared with the server container: docker.sock, for group 10001, the sessions'
#
# A failed step ends it, non-zero, and the kubelet starts it again: the sessions go on without Docker meanwhile.
set -eu

fail() {
    echo "klaude-docker: $*" >&2
    exit 1
}

if [ -b /dev/klaude-docker ]; then
    mkdir -p /var/lib/docker
    mount -t ext4 /dev/klaude-docker /var/lib/docker
fi

# The sessions' user, for --userns-remap.
grep -q '^klaude:' /etc/group || addgroup -g 10001 klaude
grep -q '^klaude:' /etc/passwd || adduser -D -H -u 10001 -G klaude klaude

# Docker assumes 1500 for its networks. An overlay pod network's links carry less, and larger packets are lost in it: TLS
# hangs in a container.
link=$({ ip route show default && ip -6 route show default; } | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -n 1)
[ -n "$link" ] || fail "no default route: cannot tell the network's MTU"
mtu=$(cat "/sys/class/net/$link/mtu")
set -- --mtu="$mtu" --default-network-opt="bridge=com.docker.network.driver.mtu=$mtu"

# A privileged container sees the cgroups of the whole machine, and dockerd would put its containers beside the pod, outside
# docker.resources.limits. Put them below this container's own group, which must first hold no process itself. (In a
# cgroup namespace its group is the root, and Docker's entrypoint does this.)
own=$(sed -n 's/^0:://p' /proc/self/cgroup)
if [ -f /sys/fs/cgroup/cgroup.controllers ] && [ "$own" != / ]; then
    group=/sys/fs/cgroup$own
    mkdir -p "$group/init"
    # Each of this container's processes; one that has ended since it was listed is no failure.
    xargs -rn1 <"$group/cgroup.procs" >"$group/init/cgroup.procs" || :
    sed 's/ / +/g; s/^/+/' "$group/cgroup.controllers" >"$group/cgroup.subtree_control"
    set -- "$@" --cgroup-parent="$own/docker"
fi

# Root in a container is the sessions' user outside it: a session owns the files its containers make in its folder, and
# `docker run -v` reaches what that user may reach.
if unshare -U true; then
    printf 'klaude:10001:1\nklaude:100000:65535\n' >/etc/subuid
    cp /etc/subuid /etc/subgid
    set -- "$@" --userns-remap=klaude
else
    echo "klaude-docker: no user namespaces: files made by containers will belong to root"
fi

# The kernel lets a container with user namespaces mount /sys only if its creator sees one with nothing mounted over its files.
# Some clusters do mount over them, kind for one: give dockerd a whole one to see.
mkdir -p /run/klaude-sysfs
mount -t sysfs sysfs /run/klaude-sysfs

# The first socket is where a `docker` in this container looks.
exec dockerd-entrypoint.sh dockerd \
    --host=unix:///var/run/docker.sock --host=unix:///run/klaude-docker/docker.sock --group=10001 "$@"
