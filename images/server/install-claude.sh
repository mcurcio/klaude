#!/bin/sh
# klaude-install-claude: download the pinned Claude Code release for this machine, verify its checksum and
# install it, so no klaude image ever carries the binary (Claude Code's licence grants no right to
# redistribute it).
#
# Installed as /usr/local/bin/klaude-install-claude in the server image; the chart runs it as the pod's
# first init container, writing to a volume that the server and API containers then mount read-only.
#
# Environment:
#   KLAUDE_CLAUDE_VERSION            required; X.Y.Z
#   KLAUDE_CLAUDE_SHA256_AMD64       required on an x86_64 machine; 64 lowercase hex (the linux-x64 checksum)
#   KLAUDE_CLAUDE_SHA256_ARM64       required on an aarch64 machine; 64 lowercase hex (the linux-arm64 checksum)
#   KLAUDE_CLAUDE_DOWNLOAD_BASE_URL  required; the release site, no trailing '/'
#                                    (the chart's default: https://downloads.claude.ai/claude-code-releases)
#   KLAUDE_CLAUDE_BIN                required (set by the image); absolute destination path of the binary
#
# What it does:
#   platform = linux-x64 for `uname -m` x86_64, linux-arm64 for aarch64
#   GET <base>/<version>/<platform>/claude into a temporary file beside the destination,
#   check its SHA-256 against this platform's variable, chmod 0755, rename onto KLAUDE_CLAUDE_BIN.
#   Whatever umask it inherits, the directories it creates are 0755 and the binary 0755: every container that
#   mounts the volume runs the binary, whatever its uid.
#   When KLAUDE_CLAUDE_BIN already holds a file with the expected checksum, it downloads nothing (a restarted
#   init container is a no-op) and sets that binary and its directory to 0755, as an install would.
#   It never leaves an unverified file at KLAUDE_CLAUDE_BIN, and removes the temporary files of an earlier run
#   that was killed mid-download.
#   The download gives up on a connection not made in 15 s or a transfer below 1 KiB/s for 60 s, and retries a
#   transient failure (a refused connection, a timeout, HTTP 408, 429 or 5xx) 3 times, so a stalled download
#   fails the init container (and the kubelet retries it) instead of hanging it.
#   The checksum is the integrity guarantee, whatever the transport.
#
# Exit status (a message naming the variable, the URL or the platform on stderr; never a file's content):
#   0  installed (or already installed) and verified
#   2  a required variable is missing or malformed
#   3  unsupported machine architecture
#   4  the download failed
#   5  checksum mismatch (the downloaded file is removed)
set -eu
# Not the inherited umask: under 077 the bin directory would be 0700, and a container with another uid could not
# reach the binary.
umask 022

fail() {
    status=$1
    shift
    echo "klaude-install-claude: $*" >&2
    exit "$status"
}

# Does the whole of $1 match the extended regular expression $2? (No newline can hide a second line.)
matches() {
    case $1 in *"
"*) return 1 ;; esac
    printf '%s\n' "$1" | grep -Eqx -- "$2"
}

# The SHA-256 of file $1, lowercase hex.
sha256_of() {
    sum=$(sha256sum -- "$1")
    echo "${sum%% *}"
}

version=${KLAUDE_CLAUDE_VERSION:-}
base_url=${KLAUDE_CLAUDE_DOWNLOAD_BASE_URL:-}
bin=${KLAUDE_CLAUDE_BIN:-}
matches "$version" '[0-9]+\.[0-9]+\.[0-9]+' || fail 2 "KLAUDE_CLAUDE_VERSION must be X.Y.Z"
case $base_url in
    '' | */) fail 2 "KLAUDE_CLAUDE_DOWNLOAD_BASE_URL must be set, without a trailing '/'" ;;
esac
case $bin in
    /*[!/]) ;;
    *) fail 2 "KLAUDE_CLAUDE_BIN must be an absolute file path" ;;
esac

machine=$(uname -m)
case $machine in
    x86_64) platform=linux-x64 sha_var=KLAUDE_CLAUDE_SHA256_AMD64 expected=${KLAUDE_CLAUDE_SHA256_AMD64:-} ;;
    aarch64) platform=linux-arm64 sha_var=KLAUDE_CLAUDE_SHA256_ARM64 expected=${KLAUDE_CLAUDE_SHA256_ARM64:-} ;;
    *) fail 3 "unsupported machine architecture: $machine (supported: x86_64, aarch64)" ;;
esac
matches "$expected" '[0-9a-f]{64}' || fail 2 "$sha_var must be 64 lowercase hex digits on this $machine machine"

dir=$(dirname -- "$bin")
if [ -f "$bin" ] && [ "$(sha256_of "$bin")" = "$expected" ]; then
    # The right bytes are not enough: a binary or directory another uid cannot use is not installed.
    chmod 0755 -- "$dir" "$bin"
    echo "klaude-install-claude: Claude Code $version ($platform) already installed at $bin"
    exit 0
fi

mkdir -p -- "$dir"
# An earlier run killed mid-download (SIGKILL, OOM) left its temporary file.
rm -f -- "$dir"/.claude-download.*
tmp=$(mktemp "$dir/.claude-download.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

url="$base_url/$version/$platform/claude"
curl -fsSL --connect-timeout 15 --speed-limit 1024 --speed-time 60 --retry 3 --retry-connrefused \
    -o "$tmp" "$url" || fail 4 "download failed: $url"
actual=$(sha256_of "$tmp")
[ "$actual" = "$expected" ] ||
    fail 5 "checksum mismatch for $url: expected $expected ($sha_var), got $actual"
chmod 0755 "$tmp"
mv -f -- "$tmp" "$bin"
echo "klaude-install-claude: installed Claude Code $version ($platform) at $bin"
