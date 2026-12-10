#!/bin/sh
# klaude-ready: is the Claude Code server's one-time setup done?
#
# Installed as /usr/local/bin/klaude-ready in BOTH images (the server's entrypoint waits on it; the API's
# status route and metric run it). It is the one judge of "set up". It reads files only and never runs
# `claude`, so running it often cannot refresh or rotate the stored login under the running server.
#
# Environment (all required):
#   HOME                  absolute path of the server's home
#   CLAUDE_CONFIG_DIR     absolute path of Claude Code's state directory (Claude Code's own variable): its sign-in
#                         and its .claude.json both live there
#   KLAUDE_WORKSPACE_DIR  the workspace directory, relative to HOME (no leading '/', no '..')
#
# Checks, in this order, the first one missing decides the answer:
#   login            a non-empty string at .claudeAiOauth.refreshToken in $CLAUDE_CONFIG_DIR/.credentials.json
#   remote-control   .remoteDialogSeen == true in $CLAUDE_CONFIG_DIR/.claude.json
#   workspace-trust  .projects["$HOME/$KLAUDE_WORKSPACE_DIR"].hasTrustDialogAccepted == true in
#                    $CLAUDE_CONFIG_DIR/.claude.json
#
# Exit status and output (stdout), the contract its callers parse:
#   0  set up; prints nothing
#   1  not set up; prints exactly one of login | remote-control | workspace-trust, and a newline
#   2  a required variable is missing or invalid; a message naming it on stderr, nothing on stdout
# A missing or unparsable file counts as its step not done (exit 1), never as an error.
set -eu

invalid() {
    echo "klaude-ready: $1" >&2
    exit 2
}

case ${HOME:-} in
    /*) ;;
    *) invalid "HOME must be set to an absolute path" ;;
esac
case ${CLAUDE_CONFIG_DIR:-} in
    /*) ;;
    *) invalid "CLAUDE_CONFIG_DIR must be set to an absolute path" ;;
esac
# One or more '/'-separated segments, none starting with '.', so no '..' and no leading '/'. jq's \A and \z
# anchor the whole value (a newline cannot slip a second line past them).
jq -ne --arg dir "${KLAUDE_WORKSPACE_DIR:-}" \
    '$dir | test("\\A[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*\\z")' >/dev/null ||
    invalid "KLAUDE_WORKSPACE_DIR must be a relative path of [A-Za-z0-9._-] segments, none starting with '.'"

credentials="$CLAUDE_CONFIG_DIR/.credentials.json"
config="$CLAUDE_CONFIG_DIR/.claude.json"

# Each check is one jq test on one file; a missing or unparsable file fails it like a false answer.
not_done() {
    echo "$1"
    exit 1
}

jq -e '.claudeAiOauth.refreshToken | type == "string" and length > 0' "$credentials" >/dev/null 2>&1 ||
    not_done login
jq -e '.remoteDialogSeen == true' "$config" >/dev/null 2>&1 ||
    not_done remote-control
jq -e --arg dir "$HOME/$KLAUDE_WORKSPACE_DIR" '.projects[$dir].hasTrustDialogAccepted == true' \
    "$config" >/dev/null 2>&1 ||
    not_done workspace-trust
