#!/bin/bash
# klaude-checkout: one shared clone per repository, and one folder (a git worktree) per session.
#
# Installed as /usr/local/bin/klaude-checkout in the server image. The entrypoint calls `prepare`; `kept` is for anyone in
# the container; Claude Code calls the others as hooks (claude-settings.json), with the hook's JSON on stdin.
#
#   klaude-checkout prepare <repository>   make the shared clone if it is missing, and set its origin to the configured URL
#       exit 0: the clone is there; 1: it is not (git's reason on stderr); 2: unknown repository
#   klaude-checkout kept <repository>      list the work that is on no remote and in no running session
#       exit 0: one line per item, oldest first (see list_kept); 1: git cannot read the shared clone; 2: unknown repository
#   klaude-checkout create                 WorktreeCreate; reads .cwd and .name
#       exit 0: stdout is exactly one line, the folder; 1: the reason is on stderr; 2: unknown repository or bad name
#       A failure reaches only Claude Code's own log. So a session that cannot have its folder is refused instead: exit 0
#       with a folder that holds nothing but the reason, and `prompt` answers every message in it with that reason.
#   klaude-checkout prompt                 UserPromptSubmit; reads .cwd
#       exit 0: stdout is empty (go on), {"decision": "block", "reason": ...}, or the standing session's additionalContext
#   klaude-checkout remove                 WorktreeRemove; reads .worktree_path
#       exit 0: the folder is gone; 1: it is kept, or the container is stopping; 2: not a folder made here
#
# Environment: HOME, KLAUDE_NAME, KLAUDE_REPOSITORIES and KLAUDE_MIN_FREE_SPACE (see klaude-entrypoint), and what git reads
# itself. CLAUDE_PROJECT_DIR, which Claude Code sets for hooks to the folder its process was started in, goes before .cwd:
# that one follows Claude's `cd`, so the standing session could pass for a session whose folder it looked into.
#
# Files:
#   ~/workspace/.repositories/<repository>.git         the shared clone (bare; the remote's branches are origin/*)
#   ~/workspace/.repositories/<repository>.git.new/    folders being made: each is moved to its place once it is whole
#   ~/workspace/.repositories/<repository>.git.trash/  folders that git found clean, on their way out
#   ~/workspace/<repository>/                          the server's folder, where its standing session sits
#   ~/workspace/<repository>/<session>/<repository>/   a session's folder
#   ~/workspace/<repository>/<session>/<name>/         a folder made from inside that session (a subagent's, for one)
#   <shared clone>/klaude-reserve                      space to give back when the volume is full to the last byte
#   <git directory of a session's folder>/klaude-setup-done, klaude-setup.log   setup succeeded there; its last output
#   /run/klaude/locks/<repository>                     held while the clone or the set of folders changes
#   /run/klaude/claims/<session>                       "<pid> <start time>" of the claude process that holds the session
#   /run/klaude/refused/<session>/reason               why that session was refused
#   /run/klaude/status/<repository>.json               {"ready": <did the last clone, fetch, space check or new folder
#                                                      succeed>, "kept": <number of items of kept work, or null when git
#                                                      cannot tell>}, for the API
#   /run/klaude/stopping                               exists while the container stops
#   /run/klaude/log                                    a FIFO the entrypoint copies to the container's log
#
# A session is live while the process in its claim runs: the server until the session's first message, then the session's
# own process. The start time tells that process from a later one with the same pid. A session that is not live is
# reclaimed when another one starts: its folders go, unless something in them is not committed (why_kept). Before a folder
# goes, refs/klaude/<session>/<folder> records its branch, or its commit when it was on none, so a session that returns
# finds its work and git never collects it. Without a record it was on the session's own branch, klaude/<session>.
#
# A folder is at its place whole, or not at all: it comes and goes by one rename. So a kill at any point, a file that cannot
# be deleted or a process that still writes leaves something in .new or .trash, never half a folder for a session. And each
# worktree has a name of its own in git, used once: what is left of one can never pass for another.
#
# Nothing uncommitted, stashed or committed is ever deleted here. Files git ignores go with the folder.
#
# The workspace may be full: nothing on the way to a refusal or to the standing session's answer writes to it.
set -euo pipefail

# Setup gets the session's own PATH. Everything else here runs the image's tools, never one installed in the home.
session_path=$PATH
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

workspace=${HOME:?}/workspace
run_dir=/run/klaude
bash_env=/usr/local/share/klaude/bash-env.sh
setup_limit=1800
clone_limit=3600
network_limit=60
git_limit=60
check_limit=60
kept_shown=50
no_answer="no answer within the time limit"
error=
# When $SECONDS must not pass: set below for each command, within Claude Code's own limit for the hook.
deadline=0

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

# clone_git <time limit in seconds> <git arguments>: git in the shared clone, within the limit and the run's deadline. Hooks
# and the file system monitor that a session configured do not run here, nor does its configuration hide untracked files.
# Its filters and credential helpers do run, as the same user, hence a limit on every call. The lock (descriptor 9) is not
# handed on: a fetch may leave a garbage collection running behind it.
clone_git() {
    local limit=$1 left=$((deadline - SECONDS))
    shift
    [ "$limit" -le "$left" ] || limit=$left
    # `timeout 0` would be no limit.
    [ "$limit" -gt 0 ] || limit=1
    timeout -k 5 "$limit" env LC_ALL=C.UTF-8 GIT_TERMINAL_PROMPT=0 git \
        -c core.hooksPath=/dev/null -c core.fsmonitor=false -c status.showUntrackedFiles=normal \
        -c worktree.useRelativePaths=false -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=60 \
        -C "$clone" "$@" 9>&-
}

# try <command>: run it with its output in $output; on failure, $error is why: git's first "error:" or "fatal:" line, as
# what follows that one can be advice; else its last line.
try() {
    local status=0
    output=$("$@" 2>&1) || status=$?
    case $status in
        0) return 0 ;;
        124 | 137) error=$no_answer ;;
        *) error=$(last_line "$(grep -m 1 -E '^(error|fatal): ' < <(printf '%s\n' "$output") || printf '%s' "$output")") ;;
    esac
    return 1
}

# The remote's default branch, in $default_branch.
find_default_branch() {
    local value ref commit=
    default_branch=
    try clone_git "$network_limit" ls-remote --symref "$url" HEAD || return 1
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

# fetch_default <time limit> [<option or refspec>...]: the default branch's newest commit, as refs/klaude-head. From the
# configured URL, not from `origin`: the sessions share that remote and may point it elsewhere, at a fork for one.
fetch_default() {
    local limit=$1
    shift
    try clone_git "$limit" fetch --quiet "$url" "$@" "+refs/heads/$default_branch:refs/klaude-head"
}

# The refs that only the sessions use: origin's default branch and HEAD, and new tags, while origin has the configured URL.
# klaude needs none of them, so a failure (a lock file that a killed git left, for one) is only logged. It may take all the
# time that is left: call it last.
update_origin() {
    local error branch=refs/remotes/origin/$default_branch
    [ "$(clone_git "$git_limit" config remote.origin.url)" = "$url" ] || return 0
    { try clone_git "$network_limit" fetch --quiet "$url" "+refs/heads/$default_branch:$branch" &&
        try clone_git "$git_limit" symbolic-ref refs/remotes/origin/HEAD "$branch"; } ||
        log "could not update origin/$default_branch: $error"
}

# make_clone <time limit of the fetch>: built beside its place and renamed into it, so a clone that exists is whole.
make_clone() {
    local final=$clone
    local clone=$final.partial
    rm -rf -- "$final.partial"
    mkdir -p -- "$clone"
    try clone_git "$git_limit" init --quiet --bare &&
        try clone_git "$git_limit" config remote.origin.url "$url" &&
        try clone_git "$git_limit" config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' &&
        find_default_branch &&
        fetch_default "$1" '+refs/heads/*:refs/remotes/origin/*' &&
        try clone_git "$git_limit" symbolic-ref refs/remotes/origin/HEAD "refs/remotes/origin/$default_branch" &&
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

# The git directory of the worktree at $1, in $git_dir. Fails unless that directory is of a worktree at just this path.
find_git_dir() {
    [ -e "$1/.git" ] && try git -C "$1" rev-parse --absolute-git-dir || return 1
    git_dir=$output
    [ "$(cat -- "$git_dir/gitdir" 2>/dev/null)" -ef "$1/.git" ]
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

# git's worktrees of the clone: their paths in $worktrees, and by path $head_of, $branch_of (empty when detached) and
# $locked (set when someone locked it).
list_worktrees() {
    local line path=''
    worktrees=()
    declare -gA head_of=() branch_of=() locked=()
    # For git's reason: the status of the loop's own git says only that it failed.
    try clone_git "$git_limit" rev-parse --git-dir || return 1
    while IFS= read -r -d '' line; do
        case $line in
            "worktree "*)
                path=${line#worktree }
                worktrees+=("$path")
                branch_of[$path]=''
                ;;
            "HEAD "*) head_of[$path]=${line#HEAD } ;;
            "branch "*) branch_of[$path]=${line#branch } ;;
            locked*) locked[$path]=1 ;;
        esac
    done < <(clone_git "$git_limit" worktree list --porcelain -z)
    wait "$!" || {
        error="git could not list the worktrees"
        return 1
    }
}

# why_kept <listed worktree>: does its folder hold something that would be lost with it, files git ignores apart? $why says
# what. The one judge, for what is removed and for what is listed as kept. Whatever it cannot tell is a reason to keep.
why_kept() {
    local git_dir file entry
    local -a entries
    why=
    [ -e "$1" ] || [ -L "$1" ] || return 1
    if [ -n "${locked[$1]:-}" ]; then
        why="locked with git worktree lock"
        return
    elif ! find_git_dir "$1"; then
        why="git does not recognise it"
        return
    fi
    # What these hold is in no commit, and status may show nothing of it: the changes of `rebase --autostash`, for one.
    for file in rebase-merge rebase-apply sequencer MERGE_HEAD MERGE_AUTOSTASH CHERRY_PICK_HEAD REVERT_HEAD BISECT_LOG; do
        [ ! -e "$git_dir/$file" ] || why="an unfinished rebase, merge or bisect"
    done
    # Warnings count: one says that git could not look into a folder.
    if ! try clone_git "$check_limit" --no-optional-locks -C "$1" status --porcelain --ignore-submodules=none; then
        # A filter that hangs does so in every folder: do not wait as long for each.
        [ "$error" != "$no_answer" ] || check_limit=1
        why="git could not check it: $error"
    elif [ -n "$output" ]; then
        why="uncommitted changes"
    fi
    [ -z "$why" ] || return 0
    # "<tag> <mode> <object> <stage>", a tab, the path. Submodules have mode 160000 and a repository of their own. A
    # lower-case tag or S marks a file that git was told not to compare (assume-unchanged, skip-worktree): status is silent
    # about it. In a sparse checkout most such files are not there.
    mapfile -d '' -t entries < <(clone_git "$git_limit" -C "$1" ls-files -v --stage -z |
        { LC_ALL=C grep -azE '^(. 160000|[a-zS]) ' || [ "$?" -eq 1 ]; })
    wait "$!" || why="git could not list its files"
    [ ! -d "$git_dir/modules" ] || why=submodules
    for entry in "${entries[@]}"; do
        file=$1/${entry#*$'\t'}
        if [[ ${entry:2:7} == "160000 " ]]; then
            why=submodules
        elif [ -e "$file" ] || [ -L "$file" ]; then
            why="files marked skip-worktree or assume-unchanged"
        fi
    done
    [ -n "$why" ]
}

# to_trash <folder>: out of its place at once, to be deleted by empty_trash.
to_trash() {
    # A folder that is moved must be writable itself.
    mkdir -p -- "$clone.trash" && chmod u+w -- "$1" && mv -T -- "$1" "$clone.trash/${EPOCHREALTIME/[^0-9]/}"
}

# Delete what is in the trash. It may take long, so call it without the lock. What cannot be deleted (a container made it as
# another user), or is still being written, is tried again when the next session starts or ends.
empty_trash() {
    local left=$((deadline - SECONDS))
    [ -n "$(ls -A -- "$clone.trash" 2>/dev/null)" ] || return 0
    # A read-only folder, such as a module cache, must be made writable first.
    # shellcheck disable=SC2016 # expanded by the inner shell
    try timeout "$((left < 1 ? 1 : left < 120 ? left : 120))" sh -c \
        'rm -rf -- "$1"/* 2>/dev/null || { chmod -R u+rwX -- "$1" 2>/dev/null; rm -rf -- "$1"/*; }' sh "$clone.trash" ||
        log "could not delete all of ~${clone#"$HOME"}.trash: $error"
}

# forget <listed worktree> [<its record>]: have git forget it, when its folder is gone.
forget() {
    local branch=${branch_of[$1]} record=${2:-}
    try clone_git "$git_limit" worktree remove --force --force "$1" || return 1
    # A branch of klaude's own that holds nothing the default branch lacks is of no more use, nor is its record.
    if [[ $branch == refs/heads/klaude/* ]] &&
        clone_git "$git_limit" merge-base --is-ancestor "$branch" refs/klaude-head 2>/dev/null &&
        try clone_git "$git_limit" branch --quiet -D "${branch#refs/heads/}" && [ -n "$record" ]; then
        try clone_git "$git_limit" symbolic-ref --delete "$record" || true
    fi
}

# retire <listed worktree>: remove $session's $folder, which why_kept finds nothing in, or which is gone already.
retire() {
    local path=$1 branch=${branch_of[$1]} record=refs/klaude/$session/$folder
    if [ -z "$branch" ]; then
        try clone_git "$git_limit" update-ref --no-deref "$record" "${head_of[$path]}" || return 1
    elif [ "$folder" = "$repo" ] && { [ "$branch" != "refs/heads/klaude/$session" ] ||
        clone_git "$git_limit" show-ref --verify --quiet "$record"; }; then
        # Only a session's own folder comes back. On the session's own branch it needs no record, unless there is an old one.
        try clone_git "$git_limit" symbolic-ref "$record" "$branch" || return 1
    fi
    if [ -e "$path" ] || [ -L "$path" ]; then
        try to_trash "$path" || return 1
    fi
    forget "$path" "$record"
}

# add_worktree <folder> <branch or commit> <options of git worktree add>: the folder appears at its place when it is whole.
# Cut short, it is left in .new, or git lists a folder that is not there: both are cleared up by the next session.
add_worktree() {
    local path=$1 at=$2 new=$clone.new/$session.${EPOCHREALTIME/[^0-9]/}
    shift 2
    # git names a worktree after the last part of the path it is made at.
    try mkdir -p -- "$clone.new" "${path%/*}" &&
        try clone_git "$deadline" worktree add --quiet "$@" "$new" "$at" &&
        try git -C "$new" rev-parse --absolute-git-dir || return 1
    # As `git worktree move` would, which refuses a repository with submodules.
    try place_worktree "$new" "$path" "$output" || return 1
    rmdir -- "$clone.new" 2>/dev/null || true
}

# place_worktree <folder> <its place> <its git directory>
place_worktree() {
    printf '%s\n' "$2/.git" >"$3/gitdir.new" && mv -f -- "$3/gitdir.new" "$3/gitdir" || return 1
    for _ in 1 2 3; do
        ! mv -T -- "$1" "$2" || return 0
        # A process that outlived the session may make the folder again and again.
        set_aside "$2" || return 1
    done
    return 1
}

# set_aside <folder>: out of the way, but not lost: git does not know it, so it may hold someone's work. list_kept names it.
set_aside() {
    [ ! -e "$1" ] && [ ! -L "$1" ] || mv -T -- "$1" "$1.old-${EPOCHREALTIME/[^0-9]/}"
}

# A little space for what reclaim must write on a volume that is full. Random, so that no file system makes less of it.
keep_reserve() {
    [ -s "$clone/klaude-reserve" ] || head -c 256K /dev/urandom >"$clone/klaude-reserve" 2>/dev/null ||
        rm -f -- "$clone/klaude-reserve"
}

# list_kept: the work of $repo that is on no remote and in no running session, a line for each, the oldest first:
#   folder ~/workspace/<repository>/<session>: <why it is kept>, branch <branch>
#   folder ~/workspace/<repository>/<session>/<name>: not one of git's worktrees
#   branch <branch>: <n> commits not pushed
#   commit <commit>: <n> commits not pushed, on no branch (session <session>)
#   stash@{<n>} <its message>
# The fourth is for a session that left its branch; its folder may be gone. Fails when git cannot tell, and prints why.
list_kept() {
    local this_repo=$repo repo session folder why path branch at ref target count message heads='' records='' stashes=''
    # Branches not to list, worktrees that are there, commits a session was on without a branch; what a session's folders
    # hold, and the branches they are on.
    local -A shown=() present=() detached=() whys=() places=()
    worktrees=()
    declare -gA branch_of=()
    if [ -d "$clone" ]; then
        if ! { list_worktrees &&
            read_refs heads for-each-ref --format='%(committerdate:unix) %(refname)' refs/heads &&
            read_refs records for-each-ref --format='%(objectname) %(refname) %(symref)' refs/klaude/; }; then
            echo "$error"
            return 1
        fi
        if clone_git "$git_limit" show-ref --verify --quiet refs/stash &&
            ! read_refs stashes log -g --format='%ct %gd %gs' refs/stash; then
            echo "$error"
            return 1
        fi
    fi
    for path in "${worktrees[@]}"; do
        locate "$path"
        [ "$repo" = "$this_repo" ] && [ -n "$folder" ] || continue
        branch=${branch_of[$path]}
        present[$session/$folder]=1
        if is_live "$session"; then
            [ -z "$branch" ] || shown[$branch]=live
        elif why_kept "$path"; then
            [ "${whys[$session]:-}" = "uncommitted changes" ] || whys[$session]=$why
            if [ -n "$branch" ]; then
                shown[$branch]=${shown[$branch]:-kept}
                places[$session]+=", branch ${branch#refs/heads/}"
            else
                places[$session]+=", commit ${head_of[$path]:0:12}"
            fi
        elif [ -z "$branch" ]; then
            detached[$session/$folder]=${head_of[$path]}
        fi
    done
    while read -r target ref path; do
        ref=${ref#refs/klaude/}
        # A symbolic record names a branch, which is listed as one.
        if [ -n "$ref" ] && [ -z "$path" ] && [ -z "${present[$ref]:-}" ] && ! is_live "${ref%%/*}"; then
            detached[$ref]=$target
        fi
    done < <(printf '%s\n' "$records")

    {
        for ref in "${!whys[@]}"; do
            path=$workspace/$this_repo/$ref
            at=$(stat -c %Y -- "$path") || at=0
            echo "$at folder ~${path#"$HOME"}: ${whys[$ref]}${places[$ref]}"
        done
        # What is left of a clone that was deleted, or was moved out of a session's way.
        shopt -s nullglob dotglob
        for path in "$workspace/$this_repo"/session_*/*; do
            locate "$path"
            [ -z "${branch_of[$path]+listed}" ] || continue
            ! is_live "$session" || continue
            at=$(stat -c %Y -- "$path") || at=0
            echo "$at folder ~${path#"$HOME"}: not one of git's worktrees"
        done
        while read -r at ref; do
            [ -n "$ref" ] && [ -z "${shown[$ref]:-}" ] || continue
            count=$(clone_git "$git_limit" rev-list --count "$ref" --not --remotes refs/klaude-head) || count=unknown
            [ "$count" = 0 ] || echo "$at branch ${ref#refs/heads/}: $count commits not pushed"
        done < <(printf '%s\n' "$heads")
        for ref in "${!detached[@]}"; do
            target=${detached[$ref]}
            count=$(clone_git "$git_limit" rev-list --count "$target" --not --remotes --branches refs/klaude-head) ||
                count=unknown
            [ "$count" != 0 ] || continue
            at=$(clone_git "$git_limit" show -s --format=%ct "$target") || at=0
            ref=${ref%%/*}
            echo "$at commit ${target:0:12}: $count commits not pushed, on no branch (session ${ref#session_})"
        done
        while read -r at ref message; do
            # "WIP on <branch>: ..." or "On <branch>: ...". One made on a running session's branch is that session's.
            [[ $message =~ ^(WIP\ on|On)\ ([^:]+): ]] && branch=${BASH_REMATCH[2]} || branch=
            [ -n "$ref" ] && [ "${shown[refs/heads/$branch]:-}" != live ] || continue
            echo "$at $ref $message"
        done < <(printf '%s\n' "$stashes")
    } | sort -n | cut -d ' ' -f 2-
}

# read_refs <variable> <git arguments>: git's output, in that variable. A warning is a failure: git left a broken ref out.
read_refs() {
    local -n into=$1
    shift
    try clone_git "$git_limit" "$@" || return 1
    if error=$(grep -m 1 '^warning: ' < <(printf '%s\n' "$output")); then
        return 1
    fi
    # shellcheck disable=SC2034 # the caller's variable
    into=$output
}

# record_status <true, false, or empty for no change> [<number of items of kept work>]: for the API. By rename, and under
# the repository's lock.
record_status() {
    local ready=$1 count=${2:-} status=$run_dir/status new=$run_dir/status/.$repo.$$
    [ -n "$ready" ] || ready=$(jq '.ready != false' "$status/$repo.json" 2>/dev/null) || ready=true
    if [ -z "$count" ]; then
        # Without a last line break, so that nothing is no line.
        if count=$(list_kept); then count=$(printf %s "$count" | grep -c '') || true; else count=null; fi
    fi
    if ! { printf '{"ready": %s, "kept": %s}\n' "$ready" "$count" >"$new" && mv -f -- "$new" "$status/$repo.json"; }; then
        log "could not record the repository's status"
    fi
}

# reclaim: remove the folders of every session that is not live. reclaim <directory>: the folders at and below it, live
# or not. Folders inside others come first, and one that still holds a kept folder is kept too. Their content goes to the
# trash: see empty_trash.
reclaim() {
    local only=${1:-} this_repo=$repo repo session folder path other why
    local -a kept=()
    local -A verdict=()
    [ -d "$clone" ] && list_worktrees || return 0
    # Cut short while they were made, under the lock that is held here: no session ever had them.
    if [ -d "$clone.new" ] && try to_trash "$clone.new"; then
        for path in "${worktrees[@]}"; do
            [[ $path != "$clone.new"/* ]] || forget "$path" || log "could not clear up an unfinished folder: $error"
        done
    fi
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
        if why_kept "$path"; then
            verdict[$session]="kept: $why"
        elif retire "$path" || { rm "$clone/klaude-reserve" 2>/dev/null && retire "$path"; }; then
            continue
        else
            verdict[$session]="could not be cleared up: $error"
        fi
        kept+=("$path")
    done < <(printf '%s\0' "${worktrees[@]}" | sort -rz)

    repo=$this_repo
    cd -- "$workspace/$repo"
    for session in "${!verdict[@]}"; do
        [ -z "$only" ] || [ "$only" = "$workspace/$repo/$session" ] || continue
        # Its claim goes with the verdict, so a kept session is named once, not at every start.
        if [ "${verdict[$session]}" != gone ] && [ -e "$run_dir/claims/$session" ]; then
            log "session ${session#session_} ${verdict[$session]}"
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
    if [ ! -d "$clone" ]; then
        make_clone "$clone_limit" || error="could not clone the repository: $error"
    elif ! try clone_git "$git_limit" config remote.origin.url "$url"; then
        error="could not set the repository's URL: $error"
    fi
    if [ -n "$error" ]; then
        record_status false
        fail 1 "$error"
    fi
    # Now, while there is space.
    mkdir -p -- "$clone.trash" && keep_reserve || true
    record_status true
}

# refuse <reason> [<more to say>]: give $session a folder that holds only the reason.
refuse() {
    local stub=$run_dir/refused/$session
    log "session ${session#session_} refused: ${1%.}"
    # Nothing of it is in use.
    rm -f -- "$run_dir/claims/$session"
    mkdir -p -- "$stub"
    printf 'klaude: %s. Archive this session and start a new one once that is fixed.%s\n' "${1%.}" "${2:+ $2}" >"$stub/reason"
    record_status false
    echo "$stub"
    exit 0
}

# The three largest folders of the workspace volume, "<folder> (<size>), ..."; fails when counting takes too long.
largest_folders() {
    local path size sizes list=
    local -a folders=()
    shopt -s nullglob
    for path in "$HOME"/* "$HOME"/.[!.]* "$workspace"/*/* "$workspace"/.repositories/* "$HOME"/.klaude/{tmp,claude/*}; do
        # The workspace and .klaude are counted by their parts; the other is the config volume.
        case $path in "$workspace" | "$HOME/.klaude" | "$HOME/.claude") continue ;; esac
        [ ! -d "$path" ] || [ -L "$path" ] || folders+=("$path")
    done
    [ "${#folders[@]}" -gt 0 ] || return 1
    # du also fails when it may not read a folder, and has counted the others then.
    sizes=$(timeout 20 du -sx -B1 -- "${folders[@]}" 2>/dev/null) || [ "$?" -ne 124 ] || return 1
    while IFS=$'\t' read -r size path; do
        path=${path//[[:cntrl:]]/}
        # By the name each is used under: nobody should take .klaude itself for something to delete.
        case $path in
            "$HOME"/.klaude/tmp) path=/tmp ;;
            "$HOME"/.klaude/claude/*) path=~/.claude/${path##*/} ;;
        esac
        list+="${list:+, }${path/#"$HOME"/"~"} ($(numfmt --to=iec-i "$size"))"
    done < <(printf '%s\n' "$sizes" | sort -rn | sed -n 1,3p)
    printf '%s' "$list"
}

# Refuse $session unless the workspace volume has room for it.
check_space() {
    local free largest
    free=$(df --output=avail -B1 -- "$workspace" | tail -n 1)
    [ "$free" -lt "$(numfmt --from=auto -- "${KLAUDE_MIN_FREE_SPACE:?}")" ] || return 0
    largest=$(largest_folders) || largest=
    refuse "$(numfmt --to=iec-i --round=down -- "$((free))") free on the workspace volume, below the $KLAUDE_MIN_FREE_SPACE a \
new session needs${largest:+. Largest: $largest}" "The \"${KLAUDE_NAME:-} $repo\" session can free space."
}

# The folder of $session, started by the server: the one it has; or a new one, on the branch or commit it was last on,
# else on a new branch from the newest default branch. Or the session is refused.
create_for_session() {
    local path=$workspace/$repo/$session/$repo record=refs/klaude/$session/$repo own=klaude/$session verb=returned branch=
    local git_dir cloned=
    claim_session
    lock_repository
    rm -rf -- "$run_dir/refused/$session"
    if find_git_dir "$path"; then
        log "session ${session#session_} returned"
        record_status ""
        echo "$path"
        return
    fi
    reclaim
    exec 9>&-
    empty_trash
    lock_repository
    check_space
    if [ ! -d "$clone" ]; then
        # With the time for finding the default branch, inside the hook's own limit.
        make_clone 480 || refuse "could not clone $repo: $error"
        cloned=1
    elif ! find_default_branch || ! fetch_default "$network_limit" --no-tags; then
        refuse "could not fetch $repo, and does not start from old code: $error"
    fi
    keep_reserve
    list_worktrees || refuse "could not read the shared clone of $repo: $error"
    # Nothing git can use is there, but maybe what a deleted clone left.
    try set_aside "$path" || refuse "could not make the session's folder: $error"
    if [ -n "${head_of[$path]:-}" ]; then
        # git still lists a folder that is gone, and would refuse to make it again.
        folder=$repo
        retire "$path" || refuse "could not make the session's folder: $error"
        list_worktrees || refuse "could not read the shared clone of $repo: $error"
    fi
    if try clone_git "$git_limit" symbolic-ref --quiet "$record"; then
        branch=$output
        # Deleted since: its own branch, then.
        clone_git "$git_limit" show-ref --verify --quiet "$branch" || branch=refs/heads/$own
    elif ! clone_git "$git_limit" show-ref --verify --quiet "$record"; then
        branch=refs/heads/$own
    fi
    if [ -z "$branch" ]; then
        set -- "$record" --detach
    elif ! clone_git "$git_limit" show-ref --verify --quiet "$branch"; then
        verb=started
        set -- refs/klaude-head --no-track -b "$own"
    elif [[ " ${branch_of[*]} " == *" $branch "* ]]; then
        # git lets only one worktree at a time have a branch checked out.
        set -- "$branch" --detach
    else
        set -- "${branch#refs/heads/}"
    fi
    add_worktree "$path" "$@" || refuse "could not make the session's folder: $error"
    log "session ${session#session_} $verb"
    record_status true
    [ -n "$cloned" ] || update_origin
    echo "$path"
}

# A folder made from inside $session (a subagent's, or one Claude switches into). It belongs to that session.
create_inside() {
    local path=$workspace/$repo/$session/${name//\//+}
    lock_repository
    [ ! -e "$path" ] || fail 1 "could not make the folder: $path exists"
    add_worktree "$path" refs/klaude-head --no-track -b "klaude/$session-$name" ||
        fail 1 "could not make the folder: $error"
    echo "$path"
}

create() {
    local git_dir part='[A-Za-z0-9_-][A-Za-z0-9._+-]*'
    if ! [[ $name =~ ^$part(/$part)*$ ]] || ! git check-ref-format "refs/klaude/${name//\//+}" ||
        ! git check-ref-format "refs/klaude/$name"; then
        fail 2 "not a name for a folder and a branch: ${name:0:100}"
    fi
    locate "$cwd"
    [ -z "$repo" ] || load_repository "$repo" || fail 2 "unknown repository $repo"
    if [[ -n $repo && -z $session && $name == bridge-?* && $name != */* ]]; then
        session=${name#bridge-}
        create_for_session
    elif [ -n "$session" ] && find_git_dir "$workspace/$repo/$session/$repo"; then
        create_inside
    else
        fail 1 "no folder is made here: start a new session for work on the repository"
    fi
}

block() {
    jq -n --arg reason "$1" '{decision: "block", reason: $reason}'
}

# What the standing session is told with every message.
prompt_standing() {
    local context kept free=
    local -a items=()
    # While a session is being made, which can take minutes, its maker holds the lock and records the status after.
    exec 9>"$run_dir/locks/$repo"
    ! flock -n 9 || free=1
    if kept=$(list_kept); then
        [ -z "$kept" ] || mapfile -t items < <(printf '%s\n' "$kept")
        [ -z "$free" ] || record_status "" "${#items[@]}"
    else
        [ -z "$free" ] || record_status "" null
        items=("$kept")
        kept=unknown
    fi
    context="This is the standing session of $repo. Its folder is no checkout: for other work on the repository, ask the \
user to start a new session. The sessions' folders are in ~/workspace/$repo, and their shared clone is \
~/workspace/.repositories/$repo.git. Pushing kept work, deleting it and freeing space may be done here, when the user asks. \
Never delete ~/.klaude: it holds /tmp and every session's history (~/.claude/projects). Delete single files in those instead."
    if [ "$kept" = unknown ]; then
        context+=$'\n'"Whether there is kept work in $repo is not known, as git cannot read the shared clone (${items[0]}). Tell \
the user. Until that is repaired, take every session's folder and the shared clone for work that is nowhere else."
    elif [ "${#items[@]}" -eq 0 ]; then
        context+=$'\n'"No kept work in $repo."
    else
        context+=$'\n'"Kept work in $repo:"$(printf '\n%s' "${items[@]:0:kept_shown}")
        [ "${#items[@]}" -le "$kept_shown" ] || context+=$'\n'"and $((${#items[@]} - kept_shown)) more"
    fi
    jq -n --arg context "$context" \
        '{hookSpecificOutput: {hookEventName: "UserPromptSubmit", additionalContext: $context}}'
}

prompt() {
    local path git_dir status=0 reason
    if [[ $cwd == "$run_dir"/refused/* ]]; then
        session=${cwd#"$run_dir"/refused/}
        block "$(cat -- "$run_dir/refused/${session%%/*}/reason" 2>/dev/null ||
            echo "klaude: this session was refused. Archive it and start a new one.")"
        return
    fi
    locate "$cwd"
    [ -n "$repo" ] && load_repository "$repo" || return 0
    path=$workspace/$repo/$session/$repo
    if [ -z "$session" ] || ! find_git_dir "$path"; then
        prompt_standing
        return
    fi
    claim_session
    [ -n "$setup" ] || return 0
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
    block "klaude: the setup script for $repo failed (exit $status): $reason. Send any message to run it again."
}

remove() {
    session=${worktree_path#"$run_dir"/refused/}
    if [[ $session != "$worktree_path" && $session =~ ^[A-Za-z0-9_-][^/]*$ ]]; then
        rm -rf -- "$run_dir/refused/$session"
        return
    fi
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
    record_status ""
    exec 9>&-
    empty_trash
    [ ! -e "$worktree_path" ] || fail 1 "kept: $worktree_path"
}

command=${1:-}
case $command in
    prepare)
        [ "$#" -eq 2 ] || fail 2 "usage: klaude-checkout prepare <repository>"
        # Of the clone and everything around it.
        deadline=$((clone_limit + 600))
        prepare "$2"
        ;;
    kept)
        [ "$#" -eq 2 ] || fail 2 "usage: klaude-checkout kept <repository>"
        load_repository "$2" || fail 2 "unknown repository $2"
        deadline=600
        kept=$(list_kept) || fail 1 "could not tell what is kept in $2: $kept"
        [ -z "$kept" ] || printf '%s\n' "$kept"
        ;;
    create | prompt | remove)
        # Read straight from stdin: the rest of the input (the user's message) is never stored.
        { IFS= read -r -d '' cwd && IFS= read -r -d '' name && IFS= read -r -d '' worktree_path; } \
            < <(jq -j '(.cwd, .name, .worktree_path) | strings // "" | ., "\u0000"') ||
            fail 2 "the hook's input is not a JSON object"
        cwd=${CLAUDE_PROJECT_DIR:-$cwd}
        # Shorter than the hook's own limit in claude-settings.json. A setup script has a limit of its own.
        case $command in
            create) deadline=570 ;;
            prompt) deadline=120 ;;
            remove) deadline=110 ;;
        esac
        "$command"
        ;;
    *) fail 2 "usage: klaude-checkout prepare <repository> | kept <repository> | create | prompt | remove" ;;
esac
