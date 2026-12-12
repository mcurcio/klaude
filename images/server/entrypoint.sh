#!/bin/bash
# klaude-entrypoint: prepare the home, wait for the sign-in, then run Claude Code's Remote Control servers: one per
# repository, or a single one in the workspace when none is configured. Signing in is the only step a person takes: the
# two questions Claude Code would still ask at a terminal (step 7) are answered here.
#
# Installed as /usr/local/bin/klaude-entrypoint in the server image; the image runs it as
# `tini -- klaude-entrypoint` (tini reaps the servers' children and forwards SIGTERM).
#
# Environment:
#   HOME                                       set by the image (/home/claude); an absolute path
#   CLAUDE_CONFIG_DIR                          set by the image (/home/claude/.claude); Claude Code's own variable:
#                                              all its state, .claude.json and the sign-in included (the chart's
#                                              config volume)
#   KLAUDE_NAME                                required; the servers' --name: alone, or followed by the repository's
#   KLAUDE_REPOSITORIES                        optional; a JSON array [{"name": ..., "url": ..., "setup": ...}]
#                                              (default []); a name is [A-Za-z0-9._-]+, not starting with '.', and
#                                              unique; setup is a bash script, or "" for none. klaude-checkout, which
#                                              Claude Code's hooks run, reads it too
#   KLAUDE_SESSIONS_PER_REPOSITORY             required with repositories; a number: the sessions a server takes
#   KLAUDE_MIN_FREE_SPACE                      required with repositories; a number and Mi, Gi or Ti: below it on the
#                                              workspace volume, klaude-checkout refuses new sessions
#   KLAUDE_MCP_SERVERS                         optional; a JSON object {"<name>": <Claude Code MCP server JSON>}
#                                              (default {}); each is registered at user scope on every start
#   GH_TOKEN                                   optional; when non-empty, git's https://github.com credential
#                                              helper reads it from the environment (never written to disk)
#   GIT_CONFIG_COUNT, GIT_CONFIG_KEY_<n>,      optional; git's own; the entrypoint appends its credential helper
#   GIT_CONFIG_VALUE_<n>                       entries after any already set
#   GIT_AUTHOR_*, GIT_COMMITTER_*              optional; git reads them itself
#   PATH                                       set by the image; holds the installed `claude`. The servers get it whole. The
#                                              commands here run without ~/.local/bin, so that nothing a session installed
#                                              stands in for one of the image's tools
#   NVM_DIR                                    set by the image (/home/claude/.nvm); where nvm keeps what it installs
#   DOCKER_HOST                                optional; when it names the socket in /run/klaude-docker (the chart's
#                                              docker.enabled), step 5 waits for Docker
#   OTEL_RESOURCE_ATTRIBUTES                   optional; OpenTelemetry's (the chart's telemetry.*); when set, each
#                                              repository's server gets klaude.repository=<repository> appended
#
# Directories: /tmp and /run/klaude are writable and this container's alone (the chart's workspace volume and a memory
# volume). klaude-checkout's header lists what is in /run/klaude. /run/klaude-setup, which the image creates, is where the
# chart mounts a memory volume that the API writes and this container only watches (step 4).
#
# Steps, in order:
#   1. Validate the variables (exit 2 naming the variable).
#   2. Empty /tmp (it outlives the container). Create $HOME/workspace and $CLAUDE_CONFIG_DIR (each a no-op where a volume
#      is mounted), and in $NVM_DIR the two links nvm needs for `nvm exec`.
#   3. When GH_TOKEN is non-empty, give the servers' environment (GIT_CONFIG_COUNT/KEY/VALUE, which outrank every
#      config file) the credential helper list for https://github.com: an empty entry, which drops any helper a
#      config file in the home names (a storing one would write the token to disk), then the helper that
#      prints username=x-access-token and password=$GH_TOKEN for `get`, read at use time.
#   4. Wait for the sign-in: run klaude-ready; exit 1 means wait, any other non-zero status exits the entrypoint with
#      it. Waiting is on file events, never a sleep loop: one watch, with one directory for each writer of the sign-in.
#      $CLAUDE_CONFIG_DIR, for a sign-in run in this container (`claude auth login`). /run/klaude-setup, where the API
#      renames a file when its sign-in ends: under VM runtimes such as Kata Containers each container's mount of a shared
#      persistent volume is its own share, and a write by another container raises no event here; a memory volume is one
#      tmpfs in the pod, whose events do reach this container (under runc and Kata). Every event is one more check;
#      klaude-ready alone judges.
#      The watch is established before each check, so a change between the check and the wait is never missed. It logs
#      one line when it starts waiting (naming the next step) and one when setup is complete.
#   5. With DOCKER_HOST on the chart's socket, wait until Docker answers, on file events in the socket's directory. When
#      none comes for 60 seconds, say so and go on: Docker being down must not end Claude Code's sessions.
#   6. Register each KLAUDE_MCP_SERVERS entry: `claude mcp remove --scope user <name>` (its failure ignored),
#      then `claude mcp add-json --scope user <name> <json>`. Values may hold ${VAR} references, which Claude
#      Code expands from the environment when it connects. Servers not in the object are left alone. A failed
#      add-json exits the entrypoint 1, naming the server: no server ever runs without a configured MCP server.
#   7. Declare the two answers Claude Code asks for at a terminal before it starts Remote Control, in
#      $CLAUDE_CONFIG_DIR/.claude.json: remoteDialogSeen = true ("Enable Remote Control?") and
#      projects["$HOME/workspace"].hasTrustDialogAccepted = true (workspace trust). One write, only when
#      either is not already true, through a temporary file renamed into place, under Claude Code's own lock on that
#      file; every other key kept. A missing, empty or blank file counts as {}; one that holds anything but a single
#      JSON object exits the entrypoint 1, naming it, and is left as it is.
#   8. Run the servers, all at once:
#        each repository     delete the lock files that a killed git left in its shared clone: no git runs yet. Then
#                            `klaude-checkout prepare`, then, whether or not that failed, in $HOME/workspace/<repository>:
#                            claude remote-control --name "$KLAUDE_NAME <repository>" --no-create-session-in-dir
#                              --spawn worktree --capacity <sessions>
#                              --settings <claude-settings.json: klaude-checkout's hooks>
#        no repositories     in $HOME/workspace: claude remote-control --name "$KLAUDE_NAME" --no-create-session-in-dir
#      No server opens a session by itself: each session is one that someone started.
#      With OTEL_RESOURCE_ATTRIBUTES set, a repository's server (and so its sessions) gets ",klaude.repository=<name>"
#      appended to it.
#      At most three repositories without a shared clone are cloned at a time; the others wait for their turn, and each
#      server starts when its own clone has ended.
#      A server's stdout is its terminal interface: log-filter.awk keeps the log's lines of it. Its stderr is copied. Each
#      line starts with the repository's name ("klaude" without repositories).
#   9. The first server to exit (it does so after a lost connection it cannot restore) ends the container, for the kubelet
#      to restart: stop the others, then exit with its status, or 1 if that is 0. On SIGTERM: stop them all, exit 0. One that has not
#      stopped 40 seconds later is killed. A server stopping waits up to 30 seconds for its sessions, then frees its folder (its
#      environment) with Anthropic; killed before that, the folder may stay served and the next start's server for it be
#      refused. A SIGTERM while the container stops after a server's exit cuts none of that time short.
#      The chart's terminationGracePeriodSeconds exceeds everything this waits for (tests/chart/test_render.py).
set -euo pipefail

session_path=$PATH
PATH=${PATH//":${HOME:-}/.local/bin:"/:}
run_dir=/run/klaude
docker_dir=/run/klaude-docker
setup_dir=/run/klaude-setup
share_dir=/usr/local/share/klaude
# Above Claude Code's own wait for its sessions as a server stops (shutdownGraceMs: 30000 in 2.1.332) plus the requests that
# then free its folder, quick on a healthy network. Each of those requests may take up to 10 s
# before it gives up (2.1.332: stop the work, archive the sessions, then deregister), about 61 s in the worst case: a server
# whose requests are that slow is killed before it frees its folder. tests/server/test_install.py reads shutdownGraceMs
# from the real Claude Code and fails when this is not 10 s above it. Recheck it on every bump of Claude Code.
stop_limit=40

log() {
    echo "klaude-entrypoint: $*"
}

fail() {
    status=$1
    shift
    echo "klaude-entrypoint: $*" >&2
    exit "$status"
}

# copy_lines <prefix>: stdin to the log, each line in one write (see show() in log-filter.awk), also one without an end. `cat`
# and `sed -u` write in pieces that can end inside a line, where another writer's line would land.
copy_lines() {
    exec mawk -W interactive -v prefix="$1" '{ printf "%s", prefix $0 "\n" }'
}

# Run klaude-ready; sets next_step (its output) and returns its status.
check_setup() {
    if next_step=$(klaude-ready); then
        return 0
    else
        return $?
    fi
}

# watch <inotifywait option or path>...: one inotifywait monitor over every path given, its events to be read from
# descriptor 3. The watch is established when this returns, so a change made after that, also while the caller checks
# something, queues an event.
watch() {
    local events_dir line
    events_dir=$(mktemp -d)
    mkfifo "$events_dir/events"
    inotifywait -m --format '%e %w%f' "$@" >"$events_dir/events" 2>&1 &
    watcher=$!
    exec 3<"$events_dir/events"
    rm -rf -- "$events_dir"
    while IFS= read -r line <&3; do
        [ "$line" != "Watches established." ] || return 0
    done
    return 1
}

unwatch() {
    kill "$watcher" 2>/dev/null || true
    exec 3<&-
}

# wait_for_docker [<seconds without an event after which it gives up>]
wait_for_docker() {
    local limit=${1:-60} version
    if watch -t "$limit" -e create,attrib,moved_to "$docker_dir"; then
        # One check now and one per event: dockerd makes its socket, then sets its owner and mode. A dockerd that has only
        # made the socket answers once it has started.
        while :; do
            if version=$(timeout "$limit" docker version --format '{{.Server.Version}}' 2>/dev/null); then
                unwatch
                log "Docker $version is ready"
                return
            fi
            IFS= read -r _ <&3 || break
        done
    fi
    unwatch
    log "Docker is not answering; sessions start without it"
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
[ -n "${KLAUDE_NAME:-}" ] || fail 2 "KLAUDE_NAME must be set"
repositories=${KLAUDE_REPOSITORIES:-}
[ -n "$repositories" ] || repositories='[]'
# jq's \A and \z anchor the whole value (a newline cannot slip a second line past them).
jq -ne --argjson repositories "$repositories" '$repositories | type == "array" and
    all(type == "object" and (.name, .url, .setup | type == "string") and .url != ""
        and (.name | test("\\A[A-Za-z0-9_-][A-Za-z0-9._-]*\\z")))
    and (map(.name) | length == (unique | length))' >/dev/null 2>&1 ||
    fail 2 "KLAUDE_REPOSITORIES must be a JSON array of {name, url, setup}, each name unique and of [A-Za-z0-9._-]"
export KLAUDE_REPOSITORIES="$repositories"
names=()
while IFS= read -r name; do
    names+=("$name")
done < <(jq -nr --argjson repositories "$repositories" '$repositories[].name')
if [ "${#names[@]}" -gt 0 ] && ! [[ ${KLAUDE_SESSIONS_PER_REPOSITORY:-} =~ ^[1-9][0-9]{0,3}$ ]]; then
    fail 2 "KLAUDE_SESSIONS_PER_REPOSITORY must be a number from 1"
fi
if [ "${#names[@]}" -gt 0 ] && ! [[ ${KLAUDE_MIN_FREE_SPACE:-} =~ ^[0-9]+[MGT]i$ ]]; then
    fail 2 "KLAUDE_MIN_FREE_SPACE must be a number followed by Mi, Gi or Ti"
fi
status=0
check_setup || status=$?
[ "$status" -ne 2 ] || fail 2 "invalid environment (see klaude-ready's message above)"
mcp_servers=${KLAUDE_MCP_SERVERS:-}
[ -n "$mcp_servers" ] || mcp_servers='{}'
jq -ne --argjson servers "$mcp_servers" '$servers | type == "object"' >/dev/null 2>&1 ||
    fail 2 "KLAUDE_MCP_SERVERS must be a JSON object"

# 2. A clean /tmp, as a container's own would be; what cannot be deleted is no reason not to start. Then the workspace and
# Claude Code's state directory (klaude-ready has checked CLAUDE_CONFIG_DIR is absolute).
[ -w /tmp ] || fail 1 "/tmp is not writable. Its folder on the workspace volume, ~/.klaude, may have been deleted: delete \
the pod, and the new one makes it again"
find /tmp -mindepth 1 -type d ! -perm -u+rwx -exec chmod u+rwx {} \; 2>/dev/null || true
find /tmp -mindepth 1 -delete || log "could not empty /tmp"
workspace="$HOME/workspace"
config="$CLAUDE_CONFIG_DIR/.claude.json"
mkdir -p -- "$workspace" "$CLAUDE_CONFIG_DIR"
# nvm is in the image and what it installs in the home, where `nvm exec` (and many a script) looks for nvm itself.
for file in nvm.sh nvm-exec; do
    [ -e "$NVM_DIR/$file" ] || { mkdir -p -- "$NVM_DIR" && ln -sf -- "/opt/nvm/$file" "$NVM_DIR/$file"; } ||
        log "could not link $file into $NVM_DIR"
done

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

# 4. Wait for the sign-in, on file events in both directories (one for each writer). Every event triggers one more
# check, which is cheap and reads one file, in CLAUDE_CONFIG_DIR.
if [ "$status" -ne 0 ]; then
    [ "$status" -eq 1 ] || exit "$status"
    watch -e close_write,moved_to,create,delete "$CLAUDE_CONFIG_DIR" "$setup_dir" ||
        fail 1 "could not watch $CLAUDE_CONFIG_DIR and $setup_dir for setup changes"

    log "waiting for setup (next step: $next_step)"
    while :; do
        status=0
        check_setup || status=$?
        [ "$status" -ne 0 ] || break
        [ "$status" -eq 1 ] || exit "$status"
        IFS= read -r _ <&3 || fail 1 "the watch for setup changes ended"
    done
    unwatch
fi
log "setup complete"

# 5. Docker.
if [ "${DOCKER_HOST:-}" = "unix://$docker_dir/docker.sock" ]; then
    wait_for_docker
fi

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

# 7. The answers Claude Code itself saves when someone accepts its two prompts at a terminal. Whoever installs klaude,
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

# 8. The servers. Hooks cannot write to the container's log: Claude Code keeps their output. They write to a FIFO that is
# held open here, so it never ends and a writer never waits for a reader.
rm -f -- "$run_dir/stopping"
mkdir -p -- "$run_dir/locks" "$run_dir/claims" "$run_dir/status"
rm -f -- "$run_dir/log" "$run_dir/clone-turns"
mkfifo -- "$run_dir/log" "$run_dir/clone-turns"
exec 4<>"$run_dir/log"
copy_lines "" <"$run_dir/log" 4>&- &
copier=$!
# One line for each clone that may run; taken by reading it, given back by writing it.
exec 5<>"$run_dir/clone-turns"
printf '\n\n\n' >&5

declare -A label_of=()
filters=()

prepare_repository() {
    # Its message is in the log. The server starts all the same: the next session tries again.
    local clone=$workspace/.repositories/$1.git
    if [ -d "$clone" ]; then
        # git never takes over the lock of a process that was killed: each would block every new session for good.
        find "$clone" -path "$clone/objects/??" -prune -o -type f -name '*.lock' -exec rm -f -- {} + ||
            log "could not delete the lock files in $clone"
        klaude-checkout prepare "$1" || true
    else
        read -r _ <&5
        klaude-checkout prepare "$1" || true
        echo >&5
    fi
}

# start_server <label> <repository, or empty> <directory> <claude remote-control arguments>
start_server() {
    local label=$1 repository=$2 directory=$3 out=$run_dir/$1.out err=$run_dir/$1.err
    shift 3
    mkdir -p -- "$directory"
    rm -f -- "$out" "$err"
    mkfifo -- "$out" "$err"
    mawk -W interactive -v name="$label" -f "$share_dir/log-filter.awk" <"$out" 4>&- &
    filters+=("$!")
    copy_lines "$label: " <"$err" 4>&- &
    filters+=("$!")
    (
        if [ -n "$repository" ]; then
            prepare_repository "$repository" >&2
        fi
        cd -- "$directory"
        export PATH="$session_path"
        # Claude Code's telemetry names the repository. Its names hold none of the list's separators (step 1).
        if [ -n "$repository" ] && [ -n "${OTEL_RESOURCE_ATTRIBUTES:-}" ]; then
            export OTEL_RESOURCE_ATTRIBUTES="$OTEL_RESOURCE_ATTRIBUTES,klaude.repository=$repository"
        fi
        exec claude remote-control "$@" 5>&-
    ) >"$out" 2>"$err" 4>&- &
    label_of[$!]=$label
}

# wait_at_most <seconds> <pid>...: wait for these children; kill those still running then. A trapped signal ends a
# `wait` early, so each child is waited for again until it has gone: a SIGTERM during the stop cuts no time short.
wait_at_most() {
    local limit=$1 timer pid
    shift
    (
        sleep "$limit"
        kill -KILL "$@" 2>/dev/null
    ) 4>&- &
    timer=$!
    for pid in "$@"; do
        while kill -0 "$pid" 2>/dev/null; do
            wait "$pid" || true
        done
    done
    kill "$timer" 2>/dev/null || true
}

# Claude Code removes the folders of its sessions as it stops: the file tells klaude-checkout to keep them.
stop_servers() {
    : >"$run_dir/stopping"
    kill -TERM "${!label_of[@]}" 2>/dev/null || true
}

terminated=
trap 'terminated=1; stop_servers' TERM INT
if [ "${#names[@]}" -eq 0 ]; then
    start_server klaude "" "$workspace" --name "$KLAUDE_NAME" --no-create-session-in-dir
fi
for name in "${names[@]}"; do
    start_server "$name" "$name" "$workspace/$name" --name "$KLAUDE_NAME $name" --no-create-session-in-dir \
        --spawn worktree --capacity "$KLAUDE_SESSIONS_PER_REPOSITORY" --settings "$share_dir/claude-settings.json"
done

# 9. The first server to end, whichever it is.
status=0
wait -n -p ended "${!label_of[@]}" || status=$?
if [ -z "$terminated" ]; then
    echo "${label_of[$ended]}: server ended (exit $status); restarting the container"
    [ "$status" -ne 0 ] || status=1
    stop_servers
else
    status=0
fi
wait_at_most "$stop_limit" "${!label_of[@]}"
# What the servers said last. A process they left behind can hold the pipes open.
wait_at_most 2 "${filters[@]}"
exec 4>&-
wait_at_most 1 "$copier"
exit "$status"
