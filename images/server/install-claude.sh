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
#   When KLAUDE_CLAUDE_BIN already holds a file with the expected checksum, it downloads nothing (a restarted
#   init container is a no-op). It never leaves an unverified file at KLAUDE_CLAUDE_BIN.
#   The checksum is the integrity guarantee, whatever the transport.
#
# Exit status (a message naming the variable, the URL or the platform on stderr; never a file's content):
#   0  installed (or already installed) and verified
#   2  a required variable is missing or malformed
#   3  unsupported machine architecture
#   4  the download failed
#   5  checksum mismatch (the downloaded file is removed)
set -eu

echo "klaude-install-claude: not implemented" >&2
exit 2
