#!/usr/bin/env bash
# An upgrade from the last chart with the old volume layout, on a throwaway kind cluster (CI): the two images are already
# `kind load`ed.
#
#   tests/chart/kind/upgrade.sh <server-image> <api-image>      e.g. klaude-server:ci klaude-api:ci
#
# Installs the published chart 0.3.0 with its own images, leaves a marker file where the sign-in is kept and one in the
# code, and upgrades to this checkout's chart. Checks:
#   - the pod is Ready on the same two claims;
#   - the server and the API both have the first marker at the path it had, ~/.claude: so they would the sign-in;
#   - the old code is at ~/old-code, the workspace volume being the whole home now;
#   - a value this chart removed is refused.
# The markers are no login, not even a made-up one: with one the server would call Anthropic.
# Needs bash, kubectl, helm and network access to ghcr.io. The pods download the real Claude Code at start, used on this
# runner only.

# Run by `sh upgrade.sh` too: re-run under bash.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 <server-image> <api-image>" >&2
  exit 2
fi

root=$(cd "$(dirname "$0")/../../.." && pwd)
chart="$root/charts/klaude"
namespace=klaude-upgrade
release=klaude
# shellcheck source=tests/chart/kind/lib.sh
. "$root/tests/chart/kind/lib.sh"

on_exit() {
  local status=$?
  if [[ $status -ne 0 ]]; then
    echo "--- diagnostics (exit $status) ---" >&2
    diagnose volumes install api server
  fi
}
trap on_exit EXIT

set_image_options "$1" "$2"
small=(
  --set "persistence.config.size=1Gi,persistence.workspace.size=1Gi"
  --set "server.resources.requests.cpu=100m,server.resources.requests.memory=256Mi"
)

# "<name> <uid>" of each claim the pod mounts.
claims() {
  local claim
  for claim in $(kubectl -n "$namespace" get deploy "$release" \
    -o jsonpath='{.spec.template.spec.volumes[*].persistentVolumeClaim.claimName}'); do
    kubectl -n "$namespace" get pvc "$claim" -o jsonpath='{.metadata.name} {.metadata.uid}{"\n"}'
  done
}

helm install "$release" oci://ghcr.io/mcurcio/charts/klaude --version 0.3.0 \
  --namespace "$namespace" --create-namespace "${small[@]}" \
  --set server.resources.requests.ephemeral-storage=100Mi \
  --wait --timeout 10m
before=$(claims)
[[ $(wc -l <<<"$before") -eq 2 ]] || fail "0.3.0 mounts other claims than two: $before"
in_container server '
  echo sign-in >/home/claude/.claude/klaude-test-marker
  mkdir /home/claude/workspace/old-code
  echo code >/home/claude/workspace/old-code/marker
'
echo "ok: 0.3.0 installed, with a marker on each claim"

upgrade() {
  helm upgrade "$release" "$chart" --namespace "$namespace" --reset-values "${small[@]}" "${image_options[@]}" \
    --set server.minFreeSpace=256Mi --set 'repositories[0].url=https://github.com/example/app.git' "$@"
}

if refused=$(upgrade --set server.workspaceDir=x --dry-run=client 2>&1); then
  fail "the chart takes server.workspaceDir, which it removed"
fi
[[ "$refused" == *workspaceDir* ]] || fail "the refusal does not name server.workspaceDir: $refused"
echo "ok: a removed value is refused"

upgrade --wait --timeout 10m
kubectl -n "$namespace" rollout status "deploy/$release" --timeout=120s
after=$(claims)
[[ "$after" == "$before" ]] || fail "the upgraded pod mounts $after, not $before"
echo "ok: the upgraded pod is Ready on the same claims"

for container in server api; do
  found=$(in_container "$container" 'cat /home/claude/.claude/klaude-test-marker') \
    || fail "$container does not see the sign-in's folder as 0.3.0 left it"
  [[ "$found" == sign-in ]] || fail "$container reads '$found' in the sign-in's folder"
done
echo "ok: the server and the API have the old sign-in's folder at the same path"

[[ $(in_container server 'cat /home/claude/old-code/marker') == code ]] || fail "the old code is not at ~/old-code"
echo "ok: the old code is at ~/old-code"
