#!/bin/sh
# klaude-ready: is the Claude Code server signed in? Signing in is its whole one-time setup.
#
# Installed as /usr/local/bin/klaude-ready in BOTH images (the server's entrypoint waits on it; the API's
# status route and metric run it). It is the one judge of "set up". It reads one file and never runs
# `claude`, so running it often cannot refresh or rotate the stored login under the running server.
#
# Environment:
#   CLAUDE_CONFIG_DIR  required; absolute path of Claude Code's state directory (Claude Code's own variable), where
#                      its sign-in lives
#
# The check:
#   login  a non-empty string at .claudeAiOauth.refreshToken in $CLAUDE_CONFIG_DIR/.credentials.json
#
# Exit status and output (stdout), the contract its callers parse:
#   0  set up; prints nothing
#   1  not set up; prints the next step, login, and a newline
#   2  CLAUDE_CONFIG_DIR is missing or invalid; a message naming it on stderr, nothing on stdout
# A missing or unparsable file counts as not signed in (exit 1), never as an error.
set -eu

case ${CLAUDE_CONFIG_DIR:-} in
    /*) ;;
    *)
        echo "klaude-ready: CLAUDE_CONFIG_DIR must be set to an absolute path" >&2
        exit 2
        ;;
esac

jq -e '.claudeAiOauth.refreshToken | type == "string" and length > 0' \
    "$CLAUDE_CONFIG_DIR/.credentials.json" >/dev/null 2>&1 || {
    echo login
    exit 1
}
