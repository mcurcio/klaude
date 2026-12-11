#!/bin/bash
# klaude-checkout: one shared clone per repository, and one folder (a git worktree) per session.
#
# Installed as /usr/local/bin/klaude-checkout in the server image. The entrypoint calls `prepare`; Claude Code calls the
# others as hooks (claude-settings.json), with the hook's JSON on stdin.
#
#   klaude-checkout prepare <repository>   make the shared clone if it is missing, and set its origin to the configured URL
#       exit 0: the clone is there; 1: it is not (git's last line on stderr); 2: unknown repository
#   klaude-checkout create                 WorktreeCreate; reads .cwd and .name
#       exit 0: stdout is exactly one line, the folder; 1: the reason is on stderr; 2: unknown repository or bad name
#   klaude-checkout prompt                 UserPromptSubmit; reads .cwd
#       exit 0: stdout is empty (go on), {"decision": "block", "reason": ...}, or the standing session's additionalContext
#   klaude-checkout remove                 WorktreeRemove; reads .worktree_path
#       exit 0: the folder is gone; 1: it is kept, or the container is stopping; 2: not a folder made here
#
# Environment: HOME, KLAUDE_REPOSITORIES (see klaude-entrypoint), and what git reads itself. CLAUDE_PROJECT_DIR, which
# Claude Code sets for hooks to the folder its process was started in, goes before .cwd: that one follows Claude's `cd`, so
# the standing session could pass for a session whose folder it looked into.
#
# Files:
#   ~/workspace/.repositories/<repository>.git         the shared clone (bare; the remote's branches are origin/*)
#   ~/workspace/<repository>/                          the server's folder, where its standing session sits
#   ~/workspace/<repository>/<session>/<repository>/   a session's folder
#   ~/workspace/<repository>/<session>/<name>/         a folder made from inside that session (a subagent's, for one)
#   <git directory of a session's folder>/klaude-setup-done, klaude-setup.log   setup succeeded there; its last output
#   /run/klaude/locks/<repository>                     held while the clone or the set of folders changes
#   /run/klaude/claims/<session>                       "<pid> <start time>" of the claude process that holds the session
#   /run/klaude/stopping                               exists while the container stops
#   /run/klaude/log                                    a FIFO the entrypoint copies to the container's log
#
# A session is live while the process in its claim runs: the server until the session's first message, then the session's
# own process. The start time tells that process from a later one with the same pid. A session that is not live is
# reclaimed when another one starts: its folders go, unless git refuses because something in them is not committed.
# Before a folder goes, refs/klaude/<session>/<folder> records its branch, or its commit when it was on none, so a
# session that returns finds its work and git never collects it.
#
# Nothing uncommitted, stashed or committed is ever deleted here. Files git ignores go with the folder.
set -euo pipefail

# Setup gets the session's own PATH. Everything else here runs the image's tools, never one installed in the home.
session_path=$PATH
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

workspace=${HOME:?}/workspace
run_dir=/run/klaude
bash_env=/usr/local/share/klaude/bash-env.sh
setup_limit=1800
error=

fail() {
    local status=$1
    shift
    echo "klaude: $*" >&2
    exit "$status"
}

# One line in the container's log. Opened for reading too, so that it never waits for a reader.
log() {
    if [ -p "$run_dir/log" ]; then
        printf '%s: %s\n' "$repo" "$*" 1<>"$run_dir/log"
    else
        printf '%s: %s\n' "$repo" "$*" >&2
    fi
}

# The last line of $1 that says anything, fit for a message.
last_line() {
    local line last=
    while IFS= read -r line; do
        line=${line//[[:cntrl:]]/}
        [[ $line =~ ^[[:space:]]*$ ]] || last=$line
    done < <(printf '%s\n' "$1")
    printf '%s' "${last:0:300}"
}

# -- git ---------------------------------------------------------------------------------------------------------------

# clone_git <time limit in seconds, 0 for none> <git arguments>: git in the shared clone. What a repository or a session
# configures must not run programs here, or hide untracked files from git's own check before it removes a folder. The
# lock (descriptor 9) is not handed on: a fetch may leave a garbage collection running behind it.
clone_git() {
    local limit=$1
    shift
    timeout "$limit" env GIT_TERMINAL_PROMPT=0 git \
        -c core.hooksPath=/dev/null -c core.fsmonitor=false -c status.showUntrackedFiles=normal \
        -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=60 \
        -C "$clone" "$@" 9>&-
}

# try <command>: run it with its output in $output; on failure, $error is why.
try() {
    local status=0
    output=$("$@" 2>&1) || status=$?
    case $status in
        0) return 0 ;;
        124) error="no answer within the time limit" ;;
        *) error=$(last_line "$output") ;;
    esac
    return 1
}

# The remote's default branch, in $default_branch.
find_default_branch() {
    local value ref commit=
    default_branch=
    try clone_git 60 ls-remote --symref origin HEAD || return 1
    # "ref: refs/heads/<branch>", a tab, HEAD; then the same for the commit.
    while IFS=$'\t' read -r value ref; do
        [ "$ref" = HEAD ] || continue
        case $value in
            "ref: refs/heads/"*) default_branch=${value#ref: refs/heads/} ;;
            "ref: "*) ;;
            *) commit=$value ;;
        esac
    done < <(printf '%s\n' "$output")
    if [ -z "$commit" ]; then
        error="the repository has no commits yet"
        return 1
    elif [ -z "$default_branch" ]; then
        error="the repository has no default branch"
        return 1
    fi
}

# fetch_origin <time limit> [<refspec>]: fetch, then point origin/HEAD at the default branch.
fetch_origin() {
    local limit=$1
    shift
    try clone_git "$limit" fetch --quiet origin "$@" &&
        try clone_git 0 symbolic-ref refs/remotes/origin/HEAD "refs/remotes/origin/$default_branch"
}

# make_clone <time limit of the fetch>: built beside its place and renamed into it, so a clone that exists is whole.
make_clone() {
    local final=$clone
    local clone=$final.partial
    rm -rf -- "$final.partial"
    mkdir -p -- "$clone"
    try clone_git 0 init --quiet --bare &&
        try clone_git 0 config remote.origin.url "$url" &&
        try clone_git 0 config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' &&
        find_default_branch &&
        fetch_origin "$1" &&
        try mv -T -- "$clone" "$final"
}

# -- repositories, sessions and folders --------------------------------------------------------------------------------

# Sets $repo, $url, $setup and $clone; fails when no such repository is configured.
load_repository() {
    # shellcheck disable=SC2016 # $name is jq's variable, not the shell's
    local entry='env.KLAUDE_REPOSITORIES | fromjson[] | select(.name == $name)'
    repo=$1
    clone=$workspace/.repositories/$repo.git
    url=$(jq -ner --arg name "$repo" "$entry | .url") && setup=$(jq -nr --arg name "$repo" "$entry | .setup")
}

lock_repository() {
    exec 9>"$run_dir/locks/$repo"
    flock 9
}

# Splits a path below ~/workspace into $repo, $session and $folder, each empty when the path has no such part. $folder is
# all the rest, with a '+' for each '/'.
locate() {
    local rest
    repo='' session='' folder=''
    [[ $1 == "$workspace"/* ]] || return 0
    rest=${1#"$workspace"/}/
    repo=${rest%%/*}
    rest=${rest#*/}
    session=${rest%%/*}
    rest=${rest#*/}
    rest=${rest%/}
    folder=${rest//\//+}
}

# Is $1 a worktree git can use?
usable_worktree() {
    [ -e "$1/.git" ] && git -C "$1" rev-parse --git-dir >/dev/null 2>&1
}

# Process $1's parent and start time, in $parent and $started.
read_process() {
    local stat fields
    stat=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
    # The fields after the command's name, which may itself hold spaces and parentheses.
    read -ra fields < <(printf '%s\n' "${stat##*) }")
    parent=${fields[1]}
    started=${fields[19]}
}

# Record the nearest claude process above this one as the holder of $session. By rename: never half a claim.
claim_session() {
    local pid=$PPID parent started new=$run_dir/claims/.$session.$$
    while [ "$pid" -gt 1 ] && read_process "$pid"; do
        if [ "$(cat "/proc/$pid/comm" 2>/dev/null)" = claude ]; then
            printf '%s %s\n' "$pid" "$started" >"$new"
            mv -f -- "$new" "$run_dir/claims/$session"
            return 0
        fi
        pid=$parent
    done
    fail 1 "not called by Claude Code"
}

is_live() {
    local pid claimed parent started
    { read -r pid claimed <"$run_dir/claims/$1"; } 2>/dev/null || return 1
    read_process "$pid" && [ "$started" = "$claimed" ]
}

# git's worktrees of the clone: their paths in $worktrees, and by path $head_of and $branch_of (empty when detached).
list_worktrees() {
    local line path=''
    worktrees=()
    declare -gA head_of=() branch_of=()
    while IFS= read -r -d '' line; do
        case $line in
            "worktree "*)
                path=${line#worktree }
                worktrees+=("$path")
                branch_of[$path]=''
                ;;
            "HEAD "*) head_of[$path]=${line#HEAD } ;;
            "branch "*) branch_of[$path]=${line#branch } ;;
        esac
    done < <(clone_git 0 worktree list --porcelain -z)
}

# Remove the listed worktree $1 ($session's $folder) if git finds nothing uncommitted in it, recording first where it
# was. Fails when the folder is kept.
remove_worktree() {
    local path=$1 branch=${branch_of[$1]} record=refs/klaude/$session/$folder
    if [ -n "$branch" ]; then
        try clone_git 0 symbolic-ref "$record" "$branch" || return 1
    else
        try clone_git 0 update-ref --no-deref "$record" "${head_of[$path]}" || return 1
    fi
    # Never --force: git refuses a changed or untracked file, a submodule and a locked worktree.
    if ! try clone_git 0 worktree remove "$path"; then
        # git judges the folder first, then deletes, and drops its own entry even when it could not delete everything (a
        # read-only folder, such as a module cache). So without the entry the folder was clean: delete the rest.
        try clone_git 0 worktree list --porcelain || return 1
        [[ $'\n'$output$'\n' != *$'\n'"worktree $path"$'\n'* ]] || return 1
        chmod -R u+w -- "${path:?}" && rm -rf -- "${path:?}" || return 1
    fi
    # A branch of klaude's own that holds nothing the default branch lacks is of no more use, nor is its record.
    if [[ $branch == refs/heads/klaude/* ]] &&
        clone_git 0 merge-base --is-ancestor "$branch" refs/remotes/origin/HEAD 2>/dev/null &&
        try clone_git 0 branch --quiet -D "${branch#refs/heads/}"; then
        try clone_git 0 symbolic-ref --delete "$record" || true
    fi
}

# reclaim: remove the folders of every session that is not live. reclaim <directory>: the folders at and below it, live
# or not. Folders inside others come first, and one that still holds a kept folder is kept too.
reclaim() {
    local only=${1:-} this_repo=$repo repo session folder path other
    local -a kept=()
    local -A verdict=()
    [ -d "$clone" ] || return 0
    list_worktrees
    while IFS= read -r -d '' path; do
        locate "$path"
        [ "$repo" = "$this_repo" ] && [ -n "$folder" ] || continue
        if [ -n "$only" ]; then
            [[ $path/ == "$only"/* ]] || continue
        else
            ! is_live "$session" || continue
        fi
        : "${verdict[$session]:=gone}"
        for other in "${kept[@]}"; do
            [[ $other != "$path"/* ]] || continue 2
        done
        if ! remove_worktree "$path"; then
            kept+=("$path")
            verdict[$session]=kept
        fi
    done < <(printf '%s\0' "${worktrees[@]}" | sort -rz)

    repo=$this_repo
    cd -- "$workspace/$repo"
    for session in "${!verdict[@]}"; do
        [ -z "$only" ] || [ "$only" = "$workspace/$repo/$session" ] || continue
        # Its claim goes with the verdict, so a kept session is named once, not at every start.
        if [ "${verdict[$session]}" = kept ] && [ -e "$run_dir/claims/$session" ]; then
            log "session ${session#session_} kept"
        fi
        rm -f -- "$run_dir/claims/$session"
        # The session's own directory, when nothing is left in it.
        rmdir -- "./$session" 2>/dev/null || true
    done
}

# -- subcommands -------------------------------------------------------------------------------------------------------

prepare() {
    load_repository "$1" || fail 2 "unknown repository $1"
    lock_repository
    if [ -d "$clone" ]; then
        try clone_git 0 config remote.origin.url "$url" || fail 1 "could not set the repository's URL: $error"
    else
        make_clone 0 || fail 1 "could not clone the repository: $error"
    fi
}

# The folder of $session, started by the server: the one it has; or a new one, on the branch or commit it was last on,
# else on a new branch from the newest default branch.
create_for_session() {
    local path=$workspace/$repo/$session/$repo record=refs/klaude/$session/$repo own=klaude/$session verb=returned branch=
    claim_session
    lock_repository
    if usable_worktree "$path"; then
        log "session ${session#session_} returned"
        echo "$path"
        return
    fi
    reclaim
    if [ ! -d "$clone" ]; then
        # With the 60 seconds for finding the default branch, 540 in all: inside the hook's own time limit.
        make_clone 480 || fail 1 "could not clone $repo: $error"
    elif ! find_default_branch ||
        ! fetch_origin 60 "+refs/heads/$default_branch:refs/remotes/origin/$default_branch"; then
        fail 1 "could not fetch $repo, and does not start from old code: $error"
    fi
    list_worktrees
    if [ -n "${head_of[$path]:-}" ]; then
        # Its folder was deleted by hand: git still lists it, and would refuse to make it again.
        folder=$repo
        remove_worktree "$path" || fail 1 "could not make the session's folder: $error"
        list_worktrees
    fi
    if try clone_git 0 symbolic-ref --quiet "$record"; then
        branch=$output
        # Deleted since: its own branch, then.
        clone_git 0 show-ref --verify --quiet "$branch" || branch=refs/heads/$own
    elif ! clone_git 0 show-ref --verify --quiet "$record"; then
        branch=refs/heads/$own
    fi
    if [ -z "$branch" ]; then
        set -- --detach "$path" "$record"
    elif ! clone_git 0 show-ref --verify --quiet "$branch"; then
        verb=started
        set -- --no-track -b "$own" "$path" refs/remotes/origin/HEAD
    elif [[ " ${branch_of[*]} " == *" $branch "* ]]; then
        # git lets only one worktree at a time have a branch checked out.
        set -- --detach "$path" "$branch"
    else
        set -- "$path" "${branch#refs/heads/}"
    fi
    try clone_git 0 worktree add --quiet "$@" || fail 1 "could not make the session's folder: $error"
    log "session ${session#session_} $verb"
    echo "$path"
}

# A folder made from inside $session (a subagent's, or one Claude switches into). It belongs to that session.
create_inside() {
    local path=$workspace/$repo/$session/${name//\//+}
    try clone_git 0 worktree add --quiet --no-track -b "klaude/$session-$name" "$path" refs/remotes/origin/HEAD ||
        fail 1 "could not make the folder: $error"
    echo "$path"
}

create() {
    local part='[A-Za-z0-9_-][A-Za-z0-9._+-]*'
    if ! [[ $name =~ ^$part(/$part)*$ ]] || ! git check-ref-format "refs/klaude/${name//\//+}" ||
        ! git check-ref-format "refs/klaude/$name"; then
        fail 2 "not a name for a folder and a branch: ${name:0:100}"
    fi
    locate "$cwd"
    [ -z "$repo" ] || load_repository "$repo" || fail 2 "unknown repository $repo"
    if [[ -n $repo && -z $session && $name == bridge-* ]]; then
        session=${name#bridge-}
        create_for_session
    elif [ -n "$session" ] && usable_worktree "$workspace/$repo/$session/$repo"; then
        create_inside
    else
        fail 1 "no folder is made here: start a new session for work on the repository"
    fi
}

prompt() {
    local path git_dir status=0 reason
    locate "$cwd"
    [ -n "$repo" ] && load_repository "$repo" || return 0
    path=$workspace/$repo/$session/$repo
    if [ -z "$session" ] || ! usable_worktree "$path"; then
        jq -n --arg context "This is the standing session of $repo. Its folder is no checkout: for work on the repository, ask the user to start a new session." \
            '{hookSpecificOutput: {hookEventName: "UserPromptSubmit", additionalContext: $context}}'
        return
    fi
    claim_session
    [ -n "$setup" ] || return 0
    git_dir=$(git -C "$path" rev-parse --absolute-git-dir)
    [ ! -e "$git_dir/klaude-setup-done" ] || return 0
    (
        cd -- "$path"
        export PATH="$session_path"
        # With nvm, and the .nvmrc version when it is installed, as in the session's own commands.
        exec /usr/bin/timeout -k 10 "$setup_limit" /bin/bash -c ". $bash_env"$'\nset -eo pipefail\n'"$setup"
    ) </dev/null >"$git_dir/klaude-setup.log" 2>&1 || status=$?
    if [ "$status" -eq 0 ]; then
        : >"$git_dir/klaude-setup-done"
        return
    fi
    log "setup failed (exit $status) in session ${session#session_}"
    reason=$(last_line "$(tail -c 4096 -- "$git_dir/klaude-setup.log")")
    jq -n --arg reason "klaude: the setup script for $repo failed (exit $status): $reason. Send any message to run it again." \
        '{decision: "block", reason: $reason}'
}

remove() {
    [ ! -e "$run_dir/stopping" ] || fail 1 "the container is stopping: $worktree_path is kept"
    locate "$worktree_path"
    if [ -z "$folder" ] || ! load_repository "$repo"; then
        fail 2 "not a session's folder: $worktree_path"
    fi
    lock_repository
    if [ "$folder" = "$repo" ]; then
        # The session itself ended: all its folders.
        reclaim "$workspace/$repo/$session"
    else
        reclaim "$worktree_path"
    fi
    [ ! -e "$worktree_path" ] || fail 1 "kept: $worktree_path"
}

command=${1:-}
case $command in
    prepare)
        [ "$#" -eq 2 ] || fail 2 "usage: klaude-checkout prepare <repository>"
        prepare "$2"
        ;;
    create | prompt | remove)
        # Read straight from stdin: the rest of the input (the user's message) is never stored.
        { IFS= read -r -d '' cwd && IFS= read -r -d '' name && IFS= read -r -d '' worktree_path; } \
            < <(jq -j '(.cwd, .name, .worktree_path) | strings // "" | ., "\u0000"') ||
            fail 2 "the hook's input is not a JSON object"
        cwd=${CLAUDE_PROJECT_DIR:-$cwd}
        "$command"
        ;;
    *) fail 2 "usage: klaude-checkout prepare <repository> | create | prompt | remove" ;;
esac
