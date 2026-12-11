#!/bin/sh
# smoke.sh <server-image>: check the built server image's contract from inside it.
#
# Prints `smoke: OK` and exits 0, or prints `smoke: FAIL: <what>` on stderr and exits 1, unless:
#   the user is 10001:10001, HOME=/home/claude, CLAUDE_CONFIG_DIR=/home/claude/.claude, DISABLE_AUTOUPDATER=1,
#   KLAUDE_CLAUDE_BIN=/opt/klaude/claude/bin/claude,
#   PATH's first entry is /opt/klaude/claude/bin; tini, git, jq, curl, inotifywait, sha256sum, mawk and flock resolve;
#   each tool for the sessions runs, and those that are no Debian package have their licence in /usr/share/doc/<tool>;
#   klaude's scripts are in /usr/local/bin, mode 0755, owned by root, and the files they use in
#   /usr/local/share/klaude, readable; the hooks name a script that is there;
#   and no file named `claude` is anywhere in the image (Claude Code's licence grants no right to redistribute it).
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: $0 <server-image>" >&2
    exit 2
fi

# shellcheck disable=SC2016
docker run --rm "$1" sh -c '
set -u
fail() {
    echo "smoke: FAIL: $*" >&2
    exit 1
}
[ "$(id -u):$(id -g)" = 10001:10001 ] || fail "user is $(id -u):$(id -g), want 10001:10001"
[ "$HOME" = /home/claude ] || fail "HOME is $HOME, want /home/claude"
[ "${CLAUDE_CONFIG_DIR:-}" = /home/claude/.claude ] ||
    fail "CLAUDE_CONFIG_DIR is ${CLAUDE_CONFIG_DIR:-unset}, want /home/claude/.claude"
[ "${DISABLE_AUTOUPDATER:-}" = 1 ] || fail "DISABLE_AUTOUPDATER is not 1"
[ "${KLAUDE_CLAUDE_BIN:-}" = /opt/klaude/claude/bin/claude ] ||
    fail "KLAUDE_CLAUDE_BIN is ${KLAUDE_CLAUDE_BIN:-unset}, want /opt/klaude/claude/bin/claude"
[ "${PATH%%:*}" = /opt/klaude/claude/bin ] || fail "PATH starts with ${PATH%%:*}, want /opt/klaude/claude/bin"
for tool in tini git jq curl inotifywait sha256sum mawk flock; do
    command -v "$tool" >/dev/null || fail "$tool not found"
done
for tool in uv uvx node npm npx bd gh gcc g++ make patch pkg-config python3 git-lfs rg file less ps xz; do
    "$tool" --version >/dev/null 2>&1 || fail "$tool does not run"
done
for run in "docker --version" "docker buildx version" "docker compose version" "ssh -V" "unzip -v" "zip -v" "mke2fs -V" \
    "bash -c \". $CLAUDE_ENV_FILE && nvm --version\""; do
    eval "$run" >/dev/null 2>&1 || fail "$run failed"
done
for tool in uv node nvm bd gh docker docker-buildx docker-compose; do
    [ -s "/usr/share/doc/$tool/LICENSE" ] || [ -s "/usr/share/doc/$tool/LICENSE.md" ] || fail "no licence of $tool"
done
for tool in docker docker-compose; do
    [ -s "/usr/share/doc/$tool/NOTICE" ] || fail "no NOTICE of $tool"
done
for script in klaude-install-claude klaude-entrypoint klaude-ready klaude-prepare-volumes klaude-checkout; do
    path=/usr/local/bin/$script
    [ -f "$path" ] || fail "$path missing"
    attributes=$(stat -c "%a %u %g" "$path")
    [ "$attributes" = "755 0 0" ] || fail "$path is mode/uid/gid $attributes, want 755 0 0"
done
share=/usr/local/share/klaude
[ -r "$share/log-filter.awk" ] || fail "$share/log-filter.awk is not readable"
for hook in $(jq -r ".hooks[][].hooks[].command | split(\" \")[0]" "$share/claude-settings.json"); do
    [ -x "$hook" ] || fail "the hook $hook is no program"
    hooks=1
done
[ "${hooks:-}" = 1 ] || fail "$share/claude-settings.json names no hook"
found=$(find / -xdev -type f -name claude 2>/dev/null || true)
[ -z "$found" ] || fail "the image contains Claude Code: $found"
'
echo "smoke: OK"
