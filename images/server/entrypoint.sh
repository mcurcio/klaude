#!/bin/sh
# klaude-entrypoint: prepare the home, wait for the one-time setup, then run Claude Code's Remote Control
# server in the workspace.
#
# Installed as /usr/local/bin/klaude-entrypoint in the server image; the image runs it as
# `tini -- klaude-entrypoint` (tini reaps the server's children and forwards SIGTERM).
#
# Environment:
#   HOME                                       set by the image (/home/claude)
#   CLAUDE_CONFIG_DIR                          set by the image (/home/claude/.claude); Claude Code's own variable:
#                                              all its state, .claude.json and the sign-in included (the chart's
#                                              config volume)
#   KLAUDE_WORKSPACE_DIR                       required; relative to HOME (no leading '/', no '..'); the chart's
#                                              workspace volume is mounted there
#   CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX  required; Claude Code reads it as the prefix of every session
#                                              the server spawns, and it is also the server's --name
#   KLAUDE_MCP_SERVERS                         optional; a JSON object {"<name>": <Claude Code MCP server JSON>}
#                                              (default {}); each is registered at user scope on every start
#   GH_TOKEN                                   optional; when non-empty, git's https://github.com credential
#                                              helper reads it from the environment (never written to disk)
#   GIT_CONFIG_COUNT, GIT_CONFIG_KEY_<n>,      optional; git's own; the entrypoint appends its credential helper
#   GIT_CONFIG_VALUE_<n>                       entries after any already set
#   GIT_AUTHOR_*, GIT_COMMITTER_*              optional; git reads them itself
#   PATH                                       set by the image; holds the installed `claude`
#
# Steps, in order:
#   1. Validate the required variables (exit 2 naming the variable).
#   2. Create $HOME/$KLAUDE_WORKSPACE_DIR and $CLAUDE_CONFIG_DIR (each a no-op where a volume is mounted).
#   3. Declare workspace trust: projects["$HOME/$KLAUDE_WORKSPACE_DIR"].hasTrustDialogAccepted = true in
#      $CLAUDE_CONFIG_DIR/.claude.json, only when missing, through a temporary file renamed into place; every other
#      key kept.
#   4. When GH_TOKEN is non-empty, give the server's environment (GIT_CONFIG_COUNT/KEY/VALUE, which outrank every
#      config file) the credential helper list for https://github.com: an empty entry, which drops any helper a
#      config file in the home names (a storing one would write the token to disk), then the helper that
#      prints username=x-access-token and password=$GH_TOKEN for `get`, read at use time.
#   5. Wait for setup: run klaude-ready; exit 1 means wait, any other non-zero status exits the entrypoint with
#      it. Waiting is on file events (inotifywait on $CLAUDE_CONFIG_DIR), never a sleep loop; the watch is
#      established before each check, so a change between the check and the wait is never missed. It logs one
#      line when it starts waiting (naming the next step) and one when setup is complete.
#   6. Register each KLAUDE_MCP_SERVERS entry: `claude mcp remove --scope user <name>` (its failure ignored),
#      then `claude mcp add-json --scope user <name> <json>`. Values may hold ${VAR} references, which Claude
#      Code expands from the environment when it connects. Servers not in the object are left alone. A failed
#      add-json exits the entrypoint 1, naming the server: the server never runs without a configured MCP server.
#   7. cd $HOME/$KLAUDE_WORKSPACE_DIR and exec claude remote-control --name "$CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX".
#
# The server exits after a lost connection it cannot restore; the kubelet then restarts the container.
set -eu

log() {
    echo "klaude-entrypoint: $*"
}

fail() {
    status=$1
    shift
    echo "klaude-entrypoint: $*" >&2
    exit "$status"
}

# Run klaude-ready; sets next_step (its output) and returns its status.
check_setup() {
    if next_step=$(klaude-ready); then
        return 0
    else
        return $?
    fi
}

# 1. Validate. klaude-ready holds the workspace path rule (exit 2, naming the variable, when it is invalid).
[ -n "${CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX:-}" ] ||
    fail 2 "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX must be set"
status=0
check_setup || status=$?
[ "$status" -ne 2 ] || fail 2 "invalid environment (see klaude-ready's message above)"
mcp_servers=${KLAUDE_MCP_SERVERS:-}
[ -n "$mcp_servers" ] || mcp_servers='{}'
jq -ne --argjson servers "$mcp_servers" '$servers | type == "object"' >/dev/null 2>&1 ||
    fail 2 "KLAUDE_MCP_SERVERS must be a JSON object"

# 2. The workspace and Claude Code's state directory (klaude-ready has checked CLAUDE_CONFIG_DIR is absolute).
workspace="$HOME/$KLAUDE_WORKSPACE_DIR"
config="$CLAUDE_CONFIG_DIR/.claude.json"
mkdir -p -- "$workspace" "$CLAUDE_CONFIG_DIR"

# 3. Workspace trust, declared: the entry Claude Code itself writes when someone accepts its trust prompt for the
# directory (trust is inherited by subdirectories). Written only when missing, atomically, keeping every other key.
if ! jq -e --arg dir "$workspace" '.projects[$dir].hasTrustDialogAccepted == true' "$config" >/dev/null 2>&1; then
    tmp=$(mktemp "$config.XXXXXX")
    if [ -s "$config" ]; then
        jq --arg dir "$workspace" '.projects[$dir].hasTrustDialogAccepted = true' "$config" >"$tmp" ||
            { rm -f -- "$tmp"; fail 1 "$config is not valid JSON; trust for $workspace not declared"; }
    else
        jq -n --arg dir "$workspace" '.projects[$dir].hasTrustDialogAccepted = true' >"$tmp"
    fi
    mv -f -- "$tmp" "$config"
fi

# 4. git's credential helper for https://github.com, in the environment the server and its sessions inherit, not
# in a config file: nothing in the home can then add to it. The empty entry first resets the helper list
# for github.com, so a helper from ~/.gitconfig (a `store` one would save the token on approval) is never asked.
# The helper names the variable, never its value, so the token is read at use time.
if [ -n "${GH_TOKEN:-}" ]; then
    helper_key=credential.https://github.com.helper
    n=${GIT_CONFIG_COUNT:-0}
    case "$n" in
        '' | *[!0-9]*) fail 2 "GIT_CONFIG_COUNT must be a number" ;;
    esac
    export "GIT_CONFIG_KEY_$n=$helper_key" "GIT_CONFIG_VALUE_$n="
    n=$((n + 1))
    # shellcheck disable=SC2016
    export "GIT_CONFIG_KEY_$n=$helper_key" \
        "GIT_CONFIG_VALUE_$n="'!f() { test "$1" = get || return 0; echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
    export GIT_CONFIG_COUNT=$((n + 1))
fi

# 5. Wait for the one-time setup, on file events. One inotifywait monitor runs for the whole wait and is
# established before each check after the first, so a change made while a check runs still queues an event.
# Every event triggers one more check, which is cheap and reads files only. Both files the check reads are in
# CLAUDE_CONFIG_DIR.
if [ "$status" -ne 0 ]; then
    [ "$status" -eq 1 ] || exit "$status"
    events_dir=$(mktemp -d)
    mkfifo "$events_dir/events"
    inotifywait -m -e close_write,moved_to,create,delete --format '%e %w%f' "$CLAUDE_CONFIG_DIR" \
        >"$events_dir/events" 2>&1 &
    watcher=$!
    exec 3<"$events_dir/events"
    rm -rf -- "$events_dir"
    while IFS= read -r line <&3; do
        [ "$line" != "Watches established." ] || break
    done
    [ "${line:-}" = "Watches established." ] || fail 1 "could not watch $CLAUDE_CONFIG_DIR for setup changes"

    log "waiting for setup (next step: $next_step)"
    while :; do
        status=0
        check_setup || status=$?
        [ "$status" -ne 0 ] || break
        [ "$status" -eq 1 ] || exit "$status"
        IFS= read -r line <&3 || fail 1 "the watch on $CLAUDE_CONFIG_DIR for setup changes ended"
    done
    kill "$watcher" 2>/dev/null || true
    exec 3<&-
fi
log "setup complete"

# 6. MCP servers, registered at user scope on every start. Each entry is passed as JSON, its ${VAR} references
# literal, for Claude Code to expand from the environment when it connects.
count=$(jq -n --argjson servers "$mcp_servers" '$servers | length')
i=0
while [ "$i" -lt "$count" ]; do
    name=$(jq -nr --argjson servers "$mcp_servers" --argjson i "$i" '$servers | keys_unsorted[$i]')
    entry=$(jq -nc --argjson servers "$mcp_servers" --arg name "$name" '$servers[$name]')
    claude mcp remove --scope user "$name" >/dev/null 2>&1 || true
    claude mcp add-json --scope user "$name" "$entry" ||
        fail 1 "could not register MCP server $name (claude mcp add-json's message is above)"
    i=$((i + 1))
done

# 7. The Remote Control server, in the workspace.
cd -- "$workspace"
exec claude remote-control --name "$CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX"
