#!/bin/sh
# fetch_claude.sh <server-image> <dest-dir>: install the chart's default Claude Code into <dest-dir> with the
# server image's own install step, for tests that need the real CLI.
#
# The version, both checksums and the download site come from charts/klaude/values.yaml (claudeCode), the one
# home of the version klaude is tested with. <dest-dir> is mounted at the image's /opt/klaude/claude, and the
# step runs as the calling user, so the files are the caller's.
#
# On success the LAST line on stdout is the installed binary's path, <dest-dir>/bin/claude, and the exit status
# is 0. Any failure exits non-zero (the install step's own status when it fails).
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: $0 <server-image> <dest-dir>" >&2
    exit 2
fi
image=$1
mkdir -p -- "$2"
dest=$(cd -- "$2" && pwd)
# Shaped like the chart's volume (an emptyDir), which any container's uid can enter: the install step runs as the
# caller, the containers that then mount <dest-dir> as their own uid. A directory made 0700 (a pytest tmp_path)
# would keep them out on Linux; Docker Desktop's file sharing hides that.
chmod 0755 "$dest"
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)

values=$(uv run --locked --project "$root" python -c '
import sys

import yaml

with open(sys.argv[1]) as f:
    claude_code = yaml.safe_load(f)["claudeCode"]
print(claude_code["version"])
print(claude_code["sha256"]["amd64"])
print(claude_code["sha256"]["arm64"])
print(claude_code["downloadBaseUrl"])
' "$root/charts/klaude/values.yaml")
{
    read -r version
    read -r sha256_amd64
    read -r sha256_arm64
    read -r base_url
} <<EOF
$values
EOF

docker run --rm \
    --user "$(id -u):$(id -g)" \
    -v "$dest:/opt/klaude/claude" \
    -e KLAUDE_CLAUDE_VERSION="$version" \
    -e KLAUDE_CLAUDE_SHA256_AMD64="$sha256_amd64" \
    -e KLAUDE_CLAUDE_SHA256_ARM64="$sha256_arm64" \
    -e KLAUDE_CLAUDE_DOWNLOAD_BASE_URL="$base_url" \
    "$image" klaude-install-claude
echo "$dest/bin/claude"
