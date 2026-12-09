#!/bin/sh
# klaude-entrypoint: prepare the home, wait for the one-time setup, then run Claude Code's Remote Control
# server in the workspace.
#
# Installed as /usr/local/bin/klaude-entrypoint in the server image; the image runs it as
# `tini -- klaude-entrypoint` (tini reaps the server's children and forwards SIGTERM).
#
# Environment:
#   HOME                                       set by the image (/home/claude); the persistent volume
#   KLAUDE_WORKSPACE_DIR                       required; relative to HOME (no leading '/', no '..')
#   CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX  required; Claude Code reads it as the prefix of every session
#                                              the server spawns, and it is also the server's --name
#   KLAUDE_MCP_SERVERS                         optional; a JSON object {"<name>": <Claude Code MCP server JSON>}
#                                              (default {}); each is registered at user scope on every start
#   GH_TOKEN                                   optional; when non-empty, git's https://github.com credential
#                                              helper reads it from the environment (never written to disk)
#   GIT_AUTHOR_*, GIT_COMMITTER_*              optional; git reads them itself
#   PATH                                       set by the image; holds the installed `claude`
#
# Steps, in order:
#   1. Validate the required variables (exit 2 naming the variable).
#   2. Create $HOME/$KLAUDE_WORKSPACE_DIR and $HOME/.claude.
#   3. Declare workspace trust: projects["$HOME/$KLAUDE_WORKSPACE_DIR"].hasTrustDialogAccepted = true in
#      $HOME/.claude.json, only when missing, through a temporary file renamed into place; every other key kept.
#   4. When GH_TOKEN is non-empty, set the credential helper (global git config) that prints
#      username=x-access-token and password=$GH_TOKEN for `get`, read at use time.
#   5. Wait for setup: run klaude-ready; exit 1 means wait, any other non-zero status exits the entrypoint with
#      it. Waiting is on file events (inotifywait on $HOME and $HOME/.claude), never a sleep loop; the watch is
#      established before each check, so a change between the check and the wait is never missed. It logs one
#      line when it starts waiting (naming the next step) and one when setup is complete.
#   6. Register each KLAUDE_MCP_SERVERS entry: `claude mcp remove --scope user <name>` (its failure ignored),
#      then `claude mcp add-json --scope user <name> <json>`. Values may hold ${VAR} references, which Claude
#      Code expands from the environment when it connects. Servers not in the object are left alone.
#   7. cd $HOME/$KLAUDE_WORKSPACE_DIR and exec claude remote-control --name "$CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX".
#
# The server exits after a lost connection it cannot restore; the kubelet then restarts the container.
set -eu

echo "klaude-entrypoint: not implemented" >&2
exit 2
