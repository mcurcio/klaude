#!/bin/sh
# klaude-prepare-volumes: make the directories the pod's containers mount, before any container mounts one. A sub-path that
# is missing at its mount would be made by the kubelet, as root.
#
# Installed as /usr/local/bin/klaude-prepare-volumes in the server image; the chart runs it as the pod's first init
# container, with both volumes mounted whole:
#   /volumes/config      .claude (Claude Code's state) and, in it, the empty places the five folders below are mounted on
#   /volumes/workspace   the home: workspace; the empty place .claude is mounted on; .klaude/claude/<folder>, the folders of
#                        ~/.claude that grow; .klaude/tmp, the server's /tmp
#
# Each directory it makes is 0700. One that exists is left as it is, so this works on a full volume and changes nothing the
# second time. Anything else in a directory's place (a file, a symbolic link) is renamed <path>.replaced-<epoch>, never
# deleted.
#
# Exit status: 0, or 1 with a message naming the path.
set -eu

fail() {
    echo "klaude-prepare-volumes: $*" >&2
    exit 1
}

# make <path>: each parent is made by a call of its own, so that none is taken through a symbolic link.
make() {
    if [ -L "$1" ] || { [ -e "$1" ] && [ ! -d "$1" ]; }; then
        aside="$1.replaced-$(date +%s)"
        mv -T -- "$1" "$aside" || fail "could not move $1 aside"
        echo "klaude-prepare-volumes: $1 was no directory: renamed $aside"
    fi
    [ -d "$1" ] || mkdir -m 0700 -- "$1" || fail "could not make $1"
}

config=/volumes/config
workspace=/volumes/workspace

make "$config/.claude"
make "$workspace/workspace"
make "$workspace/.claude"
make "$workspace/.klaude"
make "$workspace/.klaude/tmp"
make "$workspace/.klaude/claude"
for folder in projects file-history uploads child-logs telemetry; do
    make "$config/.claude/$folder"
    make "$workspace/.klaude/claude/$folder"
done
