#!/bin/sh
# Smoke test of the klaude-api image: sh tests/api/smoke.sh <api-image>
#
# Checks the image's user, jq, and that no Claude Code binary is in it. Then
# runs the server twice under a read-only root, with HOME on a planted
# directory holding a user-site .pth file and a stub ready script that reports
# `login`:
#   (a) sign-in off (the default): health, status without `login`, the
#       sign-in routes answer 404, the metrics port reports the pending step;
#   (b) sign-in on: the page carries its Content-Security-Policy, and an
#       unsafe request without Origin is refused.
# The planted .pth must never run: it runs only if the interpreter is not
# isolated (`-I`). No network; no Claude Code.
set -eu

image=${1:?usage: smoke.sh <api-image>}
port=18080
metrics_port=19090
base="http://127.0.0.1:${port}"
metrics_base="http://127.0.0.1:${metrics_port}"
want_uid=10001

cid=""
plant=$(mktemp -d)
cleanup() {
  if [ -n "$cid" ]; then
    docker rm -f "$cid" >/dev/null 2>&1 || true
  fi
  rm -rf "$plant"
}
trap cleanup EXIT

fail() {
  echo "smoke: FAIL: $*" >&2
  if [ -n "$cid" ]; then
    docker logs "$cid" >&2 || true
  fi
  exit 1
}

uid=$(docker run --rm --entrypoint id "$image" -u)
[ "$uid" = "$want_uid" ] || fail "id -u is $uid, want $want_uid"
docker run --rm --entrypoint jq "$image" --version >/dev/null || fail "jq does not run"
# Claude Code's licence grants no right to redistribute it: no image may carry the binary.
found=$(docker run --rm --user 0 --entrypoint find "$image" / -xdev -type f -name claude)
[ -z "$found" ] || fail "the image holds a file named claude: $found"

# The planted .pth (a user site under HOME, for the image's Python) and the stub ready script.
py=$(docker run --rm --entrypoint python "$image" -I -c 'import sys; print(f"python{sys.version_info[0]}.{sys.version_info[1]}")')
chmod 0777 "$plant"
mkdir -p "$plant/.local/lib/$py/site-packages"
echo "import os; open(os.path.join(os.environ['HOME'], 'pth-ran'), 'w').close()" \
  > "$plant/.local/lib/$py/site-packages/plant.pth"
printf '#!/bin/sh\necho login\nexit 1\n' > "$plant/ready.sh"
chmod -R a+rX "$plant"
work="$plant/.smoke"
mkdir -p "$work"
chmod 0777 "$work"

# start <extra docker run args...>: runs the server and waits for /healthz.
start() {
  cid=$(docker run -d \
    --read-only --tmpfs /tmp \
    -p "127.0.0.1:${port}:8080" \
    -p "127.0.0.1:${metrics_port}:9090" \
    -v "$plant:/plant" \
    -e HOME=/plant \
    -e KLAUDE_API_CLAUDE_HOME=/plant \
    -e KLAUDE_API_CLAUDE_CONFIG_DIR=/plant/.claude \
    -e KLAUDE_API_PORT=8080 \
    -e KLAUDE_API_METRICS_PORT=9090 \
    -e KLAUDE_API_READY_SCRIPT=/plant/ready.sh \
    -e KLAUDE_WORKSPACE_DIR=workspace \
    "$@" \
    "$image")
  up=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if curl -fsS -o /dev/null "$base/healthz" 2>/dev/null; then
      up=1
      break
    fi
    sleep 0.5
  done
  # The interpreter starts (and would run the .pth) before the server answers.
  [ ! -e "$plant/pth-ran" ] || fail "the planted .pth file ran: the interpreter is not isolated"
  [ "$up" = 1 ] || fail "GET /healthz never answered 200"
}

stop() {
  docker rm -f "$cid" >/dev/null
  cid=""
}

# status_of <method> <url> [curl args...]: the HTTP status code.
status_of() {
  method=$1
  url=$2
  shift 2
  curl -sS -o /dev/null -w '%{http_code}' -X "$method" "$@" "$url"
}

# --- (a) sign-in off ---------------------------------------------------------
start

code=$(curl -sS -o "$work/status.json" -w '%{http_code}' "$base/api/v1/status")
[ "$code" = 200 ] || fail "sign-in off: GET /api/v1/status is $code"
next_step=$(jq -r '.setup.next_step' "$work/status.json")
[ "$next_step" = login ] || fail "sign-in off: setup.next_step is $next_step, want login"
has_login=$(jq 'has("login")' "$work/status.json")
[ "$has_login" = false ] || fail "sign-in off: the status carries a login view"

code=$(status_of GET "$base/")
[ "$code" = 404 ] || fail "sign-in off: GET / is $code, want 404"
code=$(status_of POST "$base/api/v1/login" -H "Origin: $base" -H 'Content-Type: application/json' --data '{}')
[ "$code" = 404 ] || fail "sign-in off: POST /api/v1/login is $code, want 404"

code=$(curl -sS -o "$work/metrics.txt" -w '%{http_code}' "$metrics_base/metrics")
[ "$code" = 200 ] || fail "GET /metrics is $code"
grep -qxF 'klaude_setup_ready{next_step="login"} 0' "$work/metrics.txt" \
  || fail "/metrics does not report the login step"
grep -qxF 'klaude_setup_check_success 1' "$work/metrics.txt" || fail "/metrics does not report a working check"
stop

# --- (b) sign-in on ----------------------------------------------------------
start -e KLAUDE_API_SIGN_IN=true -e KLAUDE_CLAUDE_BIN=/bin/false

code=$(curl -sS -o /dev/null -D "$work/index.headers" -w '%{http_code}' "$base/")
[ "$code" = 200 ] || fail "sign-in on: GET / is $code"
grep -qi '^content-security-policy:' "$work/index.headers" || fail "sign-in on: GET / has no Content-Security-Policy"
code=$(status_of POST "$base/api/v1/login" -H 'Content-Type: application/json' --data '{}')
[ "$code" = 403 ] || fail "sign-in on: POST /api/v1/login without Origin is $code, want 403"
stop

[ ! -e "$plant/pth-ran" ] || fail "the planted .pth file ran: the interpreter is not isolated"
echo "smoke: OK"
