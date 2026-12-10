#!/bin/sh
# klaude-entrypoint: prepare the home, wait for the sign-in, then run Claude Code's Remote Control server in the
# workspace. Signing in is the only step a person takes: the two questions Claude Code would still ask at a
# terminal (step 6) are answered here.
#
# Installed as /usr/local/bin/klaude-entrypoint in the server image; the image runs it as
# `tini -- klaude-entrypoint` (tini reaps the server's children and forwards SIGTERM).
#
# Environment:
#   HOME                                       set by the image (/home/claude); an absolute path
#   CLAUDE_CONFIG_DIR                          set by the image (/home/claude/.claude); Claude Code's own variable:
#                                              all its state, .claude.json and the sign-in included (the chart's
#                                              config volume)
#   KLAUDE_WORKSPACE_DIR                       required; relative to HOME: '/'-separated [A-Za-z0-9._-] segments,
#                                              none starting with '.' (so no leading '/', no '..'); the chart's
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
#   3. When GH_TOKEN is non-empty, give the server's environment (GIT_CONFIG_COUNT/KEY/VALUE, which outrank every
#      config file) the credential helper list for https://github.com: an empty entry, which drops any helper a
#      config file in the home names (a storing one would write the token to disk), then the helper that
#      prints username=x-access-token and password=$GH_TOKEN for `get`, read at use time.
#   4. Wait for the sign-in: run klaude-ready; exit 1 means wait, any other non-zero status exits the entrypoint with
#      it. Waiting is on file events (inotifywait on $CLAUDE_CONFIG_DIR), never a sleep loop; the watch is
#      established before each check, so a change between the check and the wait is never missed. It logs one
#      line when it starts waiting (naming the next step) and one when setup is complete.
#   5. Register each KLAUDE_MCP_SERVERS entry: `claude mcp remove --scope user <name>` (its failure ignored),
#      then `claude mcp add-json --scope user <name> <json>`. Values may hold ${VAR} references, which Claude
#      Code expands from the environment when it connects. Servers not in the object are left alone. A failed
#      add-json exits the entrypoint 1, naming the server: the server never runs without a configured MCP server.
#   6. Declare the two answers Claude Code asks for at a terminal before it starts Remote Control, in
#      $CLAUDE_CONFIG_DIR/.claude.json: remoteDialogSeen = true ("Enable Remote Control?") and
#      projects["$HOME/$KLAUDE_WORKSPACE_DIR"].hasTrustDialogAccepted = true (workspace trust). One write, only when
#      either is not already true, through a temporary file renamed into place, under Claude Code's own lock on that
#      file; every other key kept. A missing, empty or blank file counts as {}; one that holds anything but a single
#      JSON object exits the entrypoint 1, naming it, and is left as it is.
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

# Take Claude Code's own lock on $config, so that no save of its own is lost to a write here, nor the other way round.
# The protocol is the pinned CLI's (its proper-lockfile-style lock): the lock is the directory $config.lock, whoever
# creates it holds it, the holder renews its modification time every few seconds, and removing it releases it. One
# left by a killed process is never renewed: it is taken over once it has gone 30 seconds without (Claude Code's own
# limits are 10 and 30 seconds, depending on the code path). Waiting is by trying again, as Claude Code does. Release it
# within a second: Claude Code waits 1.5 seconds or more for it, then may save without it.
lock_config() {
    renewed=none
    while ! mkdir -- "$config.lock" 2>/dev/null; do
        now=$(date +%s)
        # Empty when it was released just now, or when it cannot be created at all.
        seen=$(stat -c %Y -- "$config.lock" 2>/dev/null) || seen=
        if [ "$seen" != "$renewed" ]; then
            [ "$renewed" != none ] || log "waiting for Claude Code's lock on $config"
            renewed=$seen
            since=${seen:-$now}
            # A time in the future (another clock) counts from now.
            [ "$since" -le "$now" ] || since=$now
        fi
        if [ $((now - since)) -gt 30 ]; then
            rmdir -- "$config.lock" || fail 1 "could not take Claude Code's lock on $config ($config.lock)"
            renewed=none
        else
            sleep 0.1
        fi
    done
}

# 1. Validate. klaude-ready checks CLAUDE_CONFIG_DIR (exit 2, naming it, when it is invalid).
case ${HOME:-} in
    /*) ;;
    *) fail 2 "HOME must be set to an absolute path" ;;
esac
# One or more '/'-separated segments, none starting with '.', so no '..' and no leading '/'. jq's \A and \z
# anchor the whole value (a newline cannot slip a second line past them).
jq -ne --arg dir "${KLAUDE_WORKSPACE_DIR:-}" \
    '$dir | test("\\A[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*\\z")' >/dev/null ||
    fail 2 "KLAUDE_WORKSPACE_DIR must be a relative path of [A-Za-z0-9._-] segments, none starting with '.'"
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

# 3. git's credential helper for https://github.com, in the environment the server and its sessions inherit, not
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

# 4. Wait for the sign-in, on file events. One inotifywait monitor runs for the whole wait and is
# established before each check after the first, so a change made while a check runs still queues an event.
# Every event triggers one more check, which is cheap and reads one file, in CLAUDE_CONFIG_DIR.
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

# 5. MCP servers, registered at user scope on every start. Each entry is passed as JSON, its ${VAR} references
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

# 6. The answers Claude Code itself saves when someone accepts its two prompts at a terminal. Whoever installs klaude,
# whose one purpose is this server, and signs it in has chosen both; the pod has no terminal to ask at. (Trust is
# inherited by subdirectories.) Declared here, right before the server starts, so what a sign-in and the MCP
# registration write to the same file is already in it and kept.
#
# `claude auth login` may still be saving account details (oauthAccount) when the wait ends: the stored login ends it.
# Both sides read, merge and rename under the same lock, so neither loses the other's keys. (Claude Code creates a
# missing file without the lock, but a sign-in has written it before it shows its link: tests/api/tracer.sh checks.)
# What is left: as a Claude Code process exits it may save usage counters without the lock. Crossing with this write,
# that save could drop the answers, or this write the counters, never account details. A server without the answers
# exits, and the restarted container declares them.
#
# jq -s reads every JSON value in the file, so an empty file is none and a second value is seen, not skipped.
# shellcheck disable=SC2016 # $dir is jq's variable, not the shell's
declare_answers='
    if length == 0 then {}
    elif length == 1 and (.[0] | type) == "object" then .[0]
    else error("not one JSON object") end
    | if .remoteDialogSeen == true and .projects[$dir].hasTrustDialogAccepted == true then empty
      else .remoteDialogSeen = true | .projects[$dir].hasTrustDialogAccepted = true end'
lock_config
# A subshell, so that its exit trap cleans up and releases the lock on success and failure alike.
(
    tmp=
    trap 'rm -f -- "$tmp"; rmdir -- "$config.lock" 2>/dev/null || true' EXIT
    tmp=$(mktemp "$config.XXXXXX")
    current=$config
    [ -e "$current" ] || current=/dev/null
    jq -s --arg dir "$workspace" "$declare_answers" "$current" >"$tmp" ||
        fail 1 "$config is not a valid JSON object; could not declare Remote Control and trust"
    # Nothing is printed when both answers are already there.
    [ ! -s "$tmp" ] || mv -f -- "$tmp" "$config"
)

# 7. The Remote Control server, in the workspace.
cd -- "$workspace"
exec claude remote-control --name "$CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX"
