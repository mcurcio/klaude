#!/usr/bin/env bash
# The chart's behavioural install on a throwaway kind cluster (CI): the images are already `kind load`ed.
#
#   tests/chart/kind/install.sh <server-image> <api-image>      e.g. klaude-server:ci klaude-api:ci
#
# Installs the chart with tests/chart/kind/values.yaml and checks, while the server is signed out:
#   - the pod becomes Ready (readiness is the API serving, not the sign-in; the kubelet's probe names the pod's IP as
#     its Host, which the API's Host allowlist must take);
#   - both volumes' PVCs (config and workspace) are Bound; the server can write its home, /tmp and each folder of
#     CLAUDE_CONFIG_DIR, those that grow on the workspace volume and the rest on the config volume, but not its root;
#     the API sees neither the code nor the transcripts;
#   - the Service's EndpointSlice holds the pod with its port resolved to api.port (the API is a native sidecar);
#   - `claude --version` in the server starts with the chart's Claude Code version, and the binary is read-only;
#   - the API's status says the next step is login and carries no sign-in attempt; the sign-in route is off (404);
#   - the API answers a Host naming the Service (its three DNS forms) or an api.allowedHosts entry, and refuses a
#     DNS-rebinding Host and <service>.<namespace>, a registrable name when the namespace is a TLD (421 bad_host);
#   - the metrics say klaude_setup_ready{next_step="login"} 0 and klaude_setup_check_success 1, also to a Host naming
#     the pod's IP (as a PodMonitor's scrape does);
#   - the API reads a repository's status where the server records it, into the metrics, and cannot write it;
#   - the server logs that it is waiting for setup;
#   - Docker (an emptyDir for its data): the server's user runs a container on a folder of the workspace and owns what it
#     wrote; the container is within the sidecar's limits; with dockerd killed, Docker answers again and the server has
#     not restarted;
# then, upgraded with api.signIn.enabled=true, through a port-forward (no credentials, no code submitted):
#   - POST /api/v1/login starts an attempt that reaches awaiting_code with a link on an Anthropic sign-in host
#     whose path holds /oauth/authorize (only its host and path are printed);
# and last:
#   - after `helm uninstall` both PVCs are still there;
#   - `helm install` of the same release name, with no existingClaim, adopts those same claims;
#   - with a Docker image that cannot be pulled, the server runs all the same.
# The pod downloads the real Claude Code at start; it is used on this runner only, never republished.
# On failure it prints the pod's description and its containers' logs.
# Needs bash 4.1 or later, kubectl, helm, jq, curl and docker (holding the API image).

# Run by `sh install.sh` too: re-run under bash.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 <server-image> <api-image>" >&2
  exit 2
fi

root=$(cd "$(dirname "$0")/../../.." && pwd)
chart="$root/charts/klaude"
namespace=klaude-test
release=klaude
work=$(mktemp -d)
forwards=()
# shellcheck source=tests/chart/kind/lib.sh
. "$root/tests/chart/kind/lib.sh"

on_exit() {
  local status=$?
  for pid in "${forwards[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  if [[ $status -ne 0 ]]; then
    echo "--- diagnostics (exit $status) ---" >&2
    diagnose volumes install api docker server
  fi
  rm -rf "$work"
}
trap on_exit EXIT

# Starts a port-forward to a free local port and sets $forwarded_port once kubectl reports the forward is up
# (its first output line). Not in a subshell, so the trap can stop it.
forwarded_port=
port_forward() {
  local target=$1 remote=$2 fifo line fd
  fifo=$(mktemp -u "$work/forward.XXXXXX")
  mkfifo "$fifo"
  kubectl -n "$namespace" port-forward "$target" ":$remote" >"$fifo" 2>&1 &
  forwards+=($!)
  exec {fd}<"$fifo"
  read -r -t 60 -u "$fd" line || fail "port-forward to $target:$remote did not start"
  [[ "$line" =~ ^Forwarding\ from\ 127\.0\.0\.1:([0-9]+)\  ]] || fail "port-forward to $target:$remote: $line"
  forwarded_port=${BASH_REMATCH[1]}
}

set_image_options "$1" "$2"

install_chart() {
  helm install "$release" "$chart" \
    --namespace "$namespace" --create-namespace \
    --values "$root/tests/chart/kind/values.yaml" \
    "${image_options[@]}" \
    --wait --timeout 10m
}

install_chart

values=$(helm get values "$release" --namespace "$namespace" --all --output json)
version=$(jq -r '.claudeCode.version' <<<"$values")
api_port=$(jq -r '.service.port' <<<"$values")
api_target_port=$(jq -r '.api.port' <<<"$values")
metrics_port=$(jq -r '.metrics.port' <<<"$values")
# Both volumes' claims, in the chart's order (config, workspace): each the chart's own, as values.yaml leaves them.
claims=()
for volume in config workspace; do
  claim=$(jq -r --arg v "$volume" '.persistence[$v].existingClaim // ""' <<<"$values")
  [[ -n "$claim" ]] || claim="$release-$volume"
  claims+=("$claim")
done

kubectl -n "$namespace" wait pod -l "app.kubernetes.io/instance=$release" --for=condition=Ready --timeout=60s
echo "ok: pod Ready while signed out"

for claim in "${claims[@]}"; do
  phase=$(kubectl -n "$namespace" get pvc "$claim" -o jsonpath='{.status.phase}')
  [[ "$phase" == Bound ]] || fail "the PVC $claim is $phase, want Bound"
done
echo "ok: both PVCs Bound: ${claims[*]}"

# Writes as the server's user, and where each write landed: a volume the kubelet had to make a directory on would be
# root's. The marks are read back from the API below.
# shellcheck disable=SC2016 # expanded by the container's shell
in_container server '
  config=/home/claude/.claude
  for dir in /home/claude /home/claude/workspace /tmp /run/klaude "$config" \
    "$config/projects" "$config/file-history" "$config/uploads" "$config/child-logs" "$config/telemetry"; do
    echo mark >"$dir/kind-mark" || { echo "cannot write $dir"; exit 1; }
  done
  for dir in projects file-history uploads child-logs telemetry; do
    [ -f "/home/claude/.klaude/claude/$dir/kind-mark" ] || { echo "$dir is not on the workspace volume"; exit 1; }
  done
  ! [ -e /home/claude/.klaude/claude/kind-mark ] || { echo "the sign-in is on the workspace volume"; exit 1; }
  ! (echo mark >/kind-mark) 2>/dev/null || { echo "the root is writable"; exit 1; }
' || fail "the server's volumes are not as they should be"
echo "ok: the server writes its home, /tmp and Claude Code's folders, each on its volume, and not its root"

# The API shares the sign-in, and nothing else.
# shellcheck disable=SC2016 # expanded by the container's shell
in_container api '
  cat /home/claude/.claude/kind-mark >/dev/null
  found=$(find /home/claude -name kind-mark ! -path /home/claude/.claude/kind-mark)
  [ -z "$found" ] || { echo "the API sees $found"; exit 1; }
' || fail "the API's volumes are not as they should be"
echo "ok: the API sees the sign-in, neither the code nor the transcripts"

# The endpoints, not a port-forward (which bypasses them): the Service must resolve to the API's port on the pod.
# The endpoint controller follows readiness within moments: allow it 30 s.
# shellcheck disable=SC2016 # $p is jq's variable, not the shell's
endpoint_ports='[.items[] | select((.endpoints // []) | length > 0) | .ports // [] | .[]
  | select(.name == "http" and .port == $p)] | length'
for _ in $(seq 30); do
  slices=$(kubectl -n "$namespace" get endpointslices -l "kubernetes.io/service-name=$release" -o json)
  [[ $(jq --argjson p "$api_target_port" "$endpoint_ports" <<<"$slices") -ge 1 ]] && break
  sleep 1
done
[[ $(jq --argjson p "$api_target_port" "$endpoint_ports" <<<"$slices") -ge 1 ]] \
  || fail "the Service has no endpoint on port http=$api_target_port: $slices"
echo "ok: the Service's endpoints carry the API port $api_target_port"

installed=$(kubectl -n "$namespace" exec "deploy/$release" -c server -- claude --version)
[[ "$installed" == "$version"* ]] || fail "claude --version is '$installed', expected $version"
echo "ok: claude --version = $installed"

if kubectl -n "$namespace" exec "deploy/$release" -c server -- test -w /opt/klaude/claude/bin/claude; then
  fail "the server can write the Claude Code binary"
fi
echo "ok: the binary is read-only in the server"

port_forward "svc/$release" "$api_port"
port=$forwarded_port
status=$(curl -fsS "http://127.0.0.1:$port/api/v1/status")
[[ $(jq -r '.setup.next_step' <<<"$status") == login ]] || fail "status: next_step is not login: $status"
[[ $(jq 'has("login")' <<<"$status") == false ]] || fail "status carries a sign-in attempt: $status"
# A request the route would accept were it on (a JSON body with its length, a same-origin Origin), so a 404 can only
# mean the route is off: a bare POST is refused for its missing length (411) before any route is looked up.
code=$(curl -sS -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
  -H "Origin: http://127.0.0.1:$port" --data '{}' "http://127.0.0.1:$port/api/v1/login")
[[ "$code" == 404 ]] || fail "POST /api/v1/login answered $code with the sign-in routes off"
echo "ok: status says login; the sign-in route is off"

# DNS rebinding: a page whose own name was re-pointed at the API sends that name as its Host.
# status_for_host <port> <path> <host>: the HTTP status for a GET naming that Host.
status_for_host() {
  curl -sS -o /dev/null -w '%{http_code}' -H "Host: $3" "http://127.0.0.1:$1$2"
}
allowed_extra=$(jq -r '.api.allowedHosts[0]' <<<"$values")
for host in "$release" "$release.$namespace.svc" "$release.$namespace.svc.cluster.local" "$allowed_extra"; do
  for named in "$host" "$host:$api_port"; do
    code=$(status_for_host "$port" /api/v1/status "$named")
    [[ "$code" == 200 ]] || fail "a Host of $named answered $code, want 200"
  done
done
for host in "rebind.attacker.example:$port" "$release.$namespace"; do
  code=$(status_for_host "$port" /api/v1/status "$host")
  [[ "$code" == 421 ]] || fail "a Host of $host answered $code, want 421"
done
echo "ok: the API answers the Service's names and api.allowedHosts, refuses a rebinding Host and <svc>.<ns>"

pod=$(kubectl -n "$namespace" get pod -l "app.kubernetes.io/instance=$release" -o jsonpath='{.items[0].metadata.name}')
port_forward "pod/$pod" "$metrics_port"
port=$forwarded_port
metrics=$(curl -fsS "http://127.0.0.1:$port/metrics")
grep -qx 'klaude_setup_ready{next_step="login"} 0' <<<"$metrics" || fail "metrics lack the not-set-up series: $metrics"
grep -qx 'klaude_setup_check_success 1' <<<"$metrics" || fail "metrics lack a successful check: $metrics"
# A PodMonitor's scrape names the pod's IP:port as its Host.
pod_ip=$(kubectl -n "$namespace" get pod "$pod" -o jsonpath='{.status.podIP}')
[[ "$pod_ip" == *:* ]] && pod_ip="[$pod_ip]"
scraped=$(curl -fsS -H "Host: $pod_ip:$metrics_port" "http://127.0.0.1:$port/metrics") \
  || fail "the metrics refused a Host naming the pod's IP $pod_ip"
grep -qx 'klaude_setup_check_success 1' <<<"$scraped" || fail "metrics by the pod's IP lack a successful check"
code=$(status_for_host "$port" /metrics "rebind.attacker.example:$port")
[[ "$code" == 421 ]] || fail "the metrics answered a rebinding Host with $code, want 421"
echo "ok: metrics report setup not ready (login), also to a Host naming the pod's IP"

# As klaude-checkout records it, once the server is signed in.
in_container server '
  mkdir -p /run/klaude/status
  echo "{\"ready\": false, \"kept\": 2}" >/run/klaude/status/app.json
'
metrics=$(curl -fsS "http://127.0.0.1:$port/metrics")
grep -qx 'klaude_repository_ready{repository="app"} 0' <<<"$metrics" || fail "metrics lack the repository: $metrics"
grep -qx 'klaude_kept_sessions{repository="app"} 2' <<<"$metrics" || fail "metrics lack the kept work: $metrics"
in_container api '! (echo x >/run/klaude/status/app.json) 2>/dev/null' || fail "the API can write a repository's status"
echo "ok: the API reads the repositories' status and cannot write it"

logs=$(kubectl -n "$namespace" logs "deploy/$release" -c server)
grep -q 'waiting for setup.*login' <<<"$logs" || fail "the server log has no waiting line: $logs"
echo "ok: the server waits for setup"

docker_answers() {
  for _ in $(seq 60); do
    if in_container server 'docker version >/dev/null 2>&1'; then return; fi
    sleep 1
  done
  fail "Docker does not answer the server"
}
# restarts <container>
restarts() {
  kubectl -n "$namespace" get pod "$pod" -o jsonpath="{.status.containerStatuses[?(@.name==\"$1\")].restartCount}"
}

docker_answers
# An image without a registry: the sidecar's own busybox.
in_container docker 'tar -C / -c bin usr/bin lib/ld-musl-* lib/libc.musl-* | docker import - example/app:1 >/dev/null'
# shellcheck disable=SC2016 # expanded by the container's shell
run_a_container='
  cd /home/claude/workspace
  docker run --rm -v "$PWD:/w" example/app:1 /bin/touch /w/made
  [ "$(stat -c %u:%g made)" = 10001:10001 ]
  rm made
'
in_container server "$run_a_container" || fail "a container does not work in the workspace as the server's user"
# shellcheck disable=SC2016 # expanded by the container's shell
in_container docker '
  id=$(docker run -d --rm example/app:1 /bin/sleep 300)
  own=$(sed -n "s/^0:://p" /proc/1/cgroup)
  of_it=$(sed -n "s/^0:://p" "/proc/$(docker inspect -f "{{.State.Pid}}" "$id")/cgroup")
  docker rm -f "$id" >/dev/null
  echo "dockerd is in $own, its container in $of_it"
  case $of_it in "${own%/init}"/?*) ;; *) exit 1 ;; esac
' || fail "a container is outside the sidecar's limits"
[[ $(restarts docker) == 0 ]] || fail "the Docker sidecar restarted"
# The exec itself may be cut off as the container ends.
# shellcheck disable=SC2016 # expanded by the container's shell
in_container docker 'kill -KILL $(pidof dockerd)' || true
for _ in $(seq 60); do
  [[ $(restarts docker) == 0 ]] || break
  sleep 1
done
[[ $(restarts docker) == 1 ]] || fail "dockerd was not killed"
docker_answers
in_container server "$run_a_container" || fail "no container runs after Docker restarted"
[[ $(restarts server) == 0 ]] || fail "the server restarted with Docker"
echo "ok: Docker runs containers for the server, within its limits, and comes back without it"

# The sign-in routes on: the chart's wiring (the API's writable home, the shared binary, the switch) in a cluster.
helm upgrade "$release" "$chart" --namespace "$namespace" --reuse-values --set api.signIn.enabled=true \
  --wait --timeout 10m
kubectl -n "$namespace" rollout status "deploy/$release" --timeout=120s
port_forward "svc/$release" "$api_port"
port=$forwarded_port
view=$(curl -fsS -H 'Content-Type: application/json' -H "Origin: http://127.0.0.1:$port" --data '{}' \
  "http://127.0.0.1:$port/api/v1/login") || fail "POST /api/v1/login failed with the sign-in routes on"
attempt=$(jq -r '.attempt' <<<"$view")
state=$(jq -r '.state' <<<"$view")
for _ in $(seq 6); do
  [[ "$state" == starting ]] || break
  view=$(curl -fsS -m 15 "http://127.0.0.1:$port/api/v1/login/$attempt?after=$state")
  state=$(jq -r '.state' <<<"$view")
done
[[ "$state" == awaiting_code ]] \
  || fail "the sign-in attempt is $state ($(jq -r '.reason // "-"' <<<"$view")), want awaiting_code"
link_host=$(jq -r '.url | capture("^https://(?<h>[^/?#]+)").h' <<<"$view")
link_path=$(jq -r '.url | capture("^https://[^/?#]+(?<p>[^?#]*)").p' <<<"$view")
# The API's own list of sign-in hosts, read from its image (one home for the list).
hosts=$(docker run --rm --entrypoint python "$2" -I -c \
  'from klaude_api.terminal import LOGIN_HOSTS; print(" ".join(sorted(LOGIN_HOSTS)))')
[[ " $hosts " == *" $link_host "* ]] || fail "the link's host $link_host is not in LOGIN_HOSTS ($hosts)"
[[ "$link_path" == */oauth/authorize* ]] || fail "the link's path is $link_path"
echo "ok: sign-in on: awaiting_code, link https://$link_host$link_path"

claim_uids=()
for claim in "${claims[@]}"; do
  claim_uids+=("$(kubectl -n "$namespace" get pvc "$claim" -o jsonpath='{.metadata.uid}')")
done
helm uninstall "$release" --namespace "$namespace" --wait
for claim in "${claims[@]}"; do
  kubectl -n "$namespace" get pvc "$claim" >/dev/null || fail "the PVC $claim was deleted on uninstall"
done
echo "ok: both PVCs outlive the release"

# The kept claims still carry this release's ownership metadata, so a same-name install adopts them.
install_chart
for i in "${!claims[@]}"; do
  [[ $(kubectl -n "$namespace" get pvc "${claims[$i]}" -o jsonpath='{.metadata.uid}') == "${claim_uids[$i]}" ]] \
    || fail "the reinstalled release did not keep the PVC ${claims[$i]}"
done
mounted=$(kubectl -n "$namespace" get deploy "$release" \
  -o jsonpath='{.spec.template.spec.volumes[?(@.persistentVolumeClaim)].persistentVolumeClaim.claimName}')
[[ "$mounted" == "${claims[*]}" ]] || fail "the reinstalled pod mounts $mounted, not ${claims[*]}"
echo "ok: a same-name reinstall adopts both kept PVCs"

helm upgrade "$release" "$chart" --namespace "$namespace" --reuse-values \
  --set docker.image.repository=registry.invalid/docker,docker.image.digest=
waiting=
for _ in $(seq 120); do
  # "<docker's reason for waiting> <when the server started>" of the pod that has the new image.
  waiting=$(kubectl -n "$namespace" get pod -l "app.kubernetes.io/instance=$release" -o json | jq -r '
    .items[] | select(any(.spec.containers[]; .image | startswith("registry.invalid/"))) | .status.containerStatuses // []
    | map({key: .name, value: .state}) | from_entries
    | "\(.docker.waiting.reason) \(.server.running.startedAt)"')
  [[ ! "$waiting" =~ ^(ErrImagePull|ImagePullBackOff)\ 2 ]] || break
  sleep 1
done
[[ "$waiting" =~ ^(ErrImagePull|ImagePullBackOff)\ 2 ]] || fail "without Docker's image: docker and the server are: $waiting"
echo "ok: the server runs without Docker's image"
