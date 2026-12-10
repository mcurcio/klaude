#!/bin/sh
# Tracer: the real Claude Code CLI through the control API, to the sign-in
# link and no further. No credentials; it never submits a code.
#
#   sh tests/api/tracer.sh <api-image> <claude-binary>
#
# The container runs as the chart runs it: read-only root, its own /tmp, the
# home's paths as the chart lays them out, with only CLAUDE_CONFIG_DIR writable
# (a fresh, empty <home>/.claude; the rest of the home read-only, so a CLI that
# writes its state outside CLAUDE_CONFIG_DIR, where the API and klaude-ready do
# not look, fails here), the binary mounted read-only where the install step
# puts it, sign-in on, and the image's OWN ready script: a fresh config
# directory must report `login`, so the API and the server image share one judge.
# It passes only when the attempt reaches awaiting_code with a link on one of
# the API's LOGIN_HOSTS (read from the image, so the list has one home) whose
# path holds /oauth/authorize, and the container then exits 0 on `docker stop`.
# The link must also carry the address set here as its login_hint: it is what the
# real CLI makes of `--email` (the kind install covers a sign-in without one).
# It prints the link's host and path, never its query.
set -eu

image=${1:?usage: tracer.sh <api-image> <claude-binary>}
binary=${2:?usage: tracer.sh <api-image> <claude-binary>}
port=18081
metrics_port=19091
base="http://127.0.0.1:${port}"
home=/home/claude
config="$home/.claude"
email=someone@example.com

binary_dir=$(cd "$(dirname "$binary")" && pwd)
binary="$binary_dir/$(basename "$binary")"
[ -x "$binary" ] || { echo "tracer: $binary is not an executable file" >&2; exit 1; }

cid=""
work=$(mktemp -d)
cleanup() {
  if [ -n "$cid" ]; then
    docker rm -f "$cid" >/dev/null 2>&1 || true
  fi
  rm -rf "$work"
}
trap cleanup EXIT

fail() {
  echo "tracer: FAIL: $*" >&2
  if [ -n "$cid" ]; then
    docker logs "$cid" >&2 || true
  fi
  exit 1
}

hosts=$(docker run --rm --entrypoint python "$image" -I -c \
  'from klaude_api.terminal import LOGIN_HOSTS; print(" ".join(sorted(LOGIN_HOSTS)))')

cid=$(docker run -d \
  --read-only --tmpfs /tmp \
  --tmpfs "$config:uid=10001,gid=10001" \
  -v "$binary:/opt/klaude/claude/bin/claude:ro" \
  -p "127.0.0.1:${port}:8080" \
  -e KLAUDE_API_PORT=8080 \
  -e KLAUDE_API_METRICS_PORT=9090 \
  -p "127.0.0.1:${metrics_port}:9090" \
  -e KLAUDE_API_CLAUDE_HOME="$home" \
  -e KLAUDE_API_CLAUDE_CONFIG_DIR="$config" \
  -e KLAUDE_API_SIGN_IN=true \
  -e KLAUDE_API_SIGN_IN_EMAIL="$email" \
  "$image")

up=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  if curl -fsS -o /dev/null "$base/healthz" 2>/dev/null; then
    up=1
    break
  fi
  sleep 0.5
done
[ "$up" = 1 ] || fail "GET /healthz never answered 200"

code=$(curl -sS -o "$work/status.json" -w '%{http_code}' "$base/api/v1/status")
[ "$code" = 200 ] || fail "GET /api/v1/status is $code"
next_step=$(jq -r '.setup.next_step' "$work/status.json")
[ "$next_step" = login ] || fail "the image's ready script reports $next_step for a fresh home, want login"

code=$(curl -sS -o "$work/view.json" -w '%{http_code}' -X POST \
  -H "Origin: $base" -H 'Content-Type: application/json' --data '{}' \
  "$base/api/v1/login")
[ "$code" = 202 ] || fail "POST /api/v1/login is $code"
attempt=$(jq -r '.attempt' "$work/view.json")
state=$(jq -r '.state' "$work/view.json")

polls=0
while [ "$state" = starting ] && [ "$polls" -lt 6 ]; do
  polls=$((polls + 1))
  code=$(curl -sS -m 15 -o "$work/view.json" -w '%{http_code}' \
    "$base/api/v1/login/$attempt?after=$state")
  [ "$code" = 200 ] || fail "GET /api/v1/login/<attempt> is $code"
  state=$(jq -r '.state' "$work/view.json")
done

reason=$(jq -r '.reason // "-"' "$work/view.json")
if [ "$state" != awaiting_code ]; then
  echo "tracer: state $state, reason $reason" >&2
  echo "tracer: detail:" >&2
  jq -r '.detail // "-"' "$work/view.json" >&2
  fail "the attempt did not reach awaiting_code"
fi

# The link's host and path, never its query.
link_host=$(jq -r '.url | capture("^https://(?<h>[^/?#]+)").h' "$work/view.json")
link_path=$(jq -r '.url | capture("^https://[^/?#]+(?<p>[^?#]*)").p' "$work/view.json")
case " $hosts " in
  *" $link_host "*) ;;
  *) fail "the link's host $link_host is not in LOGIN_HOSTS ($hosts)" ;;
esac
case "$link_path" in
  */oauth/authorize*) ;;
  *) fail "the link's path $link_path has no /oauth/authorize" ;;
esac
hint=$(jq -r '.url | capture("[?&]login_hint=(?<e>[^&#]*)").e' "$work/view.json")
[ "$hint" = "someone%40example.com" ] || fail "the link's login_hint is '$hint', not the address the CLI was given"
if docker logs "$cid" 2>&1 | grep -q someone; then
  fail "the log holds the address"
fi
echo "tracer: awaiting_code, link https://$link_host$link_path"

# The server's entrypoint relies on it: later saves of a file that exists take Claude Code's lock on it.
docker exec "$cid" test -s "$config/.claude.json" || fail "the sign-in shows its link before it writes .claude.json"

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "### klaude-api tracer (the real CLI)"
    echo
    echo "| state | link host | link path |"
    echo "| --- | --- | --- |"
    echo "| \`$state\` | \`$link_host\` | \`$link_path\` |"
  } >> "$GITHUB_STEP_SUMMARY"
fi

docker stop -t 10 "$cid" >/dev/null
exit_code=$(docker inspect -f '{{.State.ExitCode}}' "$cid")
[ "$exit_code" = 0 ] || fail "the server exited $exit_code on SIGTERM, want 0"

echo "tracer: OK"
