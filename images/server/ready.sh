#!/bin/sh
# klaude-ready: is the Claude Code server's one-time setup done?
#
# Installed as /usr/local/bin/klaude-ready in BOTH images (the server's entrypoint waits on it; the API's
# status route and metric run it). It is the one judge of "set up". It reads files only and never runs
# `claude`, so running it often cannot refresh or rotate the stored login under the running server.
#
# Environment (both required):
#   HOME                  absolute path of the server's home
#   KLAUDE_WORKSPACE_DIR  the workspace directory, relative to HOME (no leading '/', no '..')
#
# Checks, in this order, the first one missing decides the answer:
#   login            a non-empty string at .claudeAiOauth.refreshToken in $HOME/.claude/.credentials.json
#   remote-control   .remoteDialogSeen == true in $HOME/.claude.json
#   workspace-trust  .projects["$HOME/$KLAUDE_WORKSPACE_DIR"].hasTrustDialogAccepted == true in $HOME/.claude.json
#
# Exit status and output (stdout), the contract its callers parse:
#   0  set up; prints nothing
#   1  not set up; prints exactly one of login | remote-control | workspace-trust, and a newline
#   2  a required variable is missing or invalid; a message naming it on stderr, nothing on stdout
# A missing or unparsable file counts as its step not done (exit 1), never as an error.
set -eu

echo "klaude-ready: not implemented" >&2
exit 2
