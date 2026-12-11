# syntax=docker/dockerfile:1
#
# klaude's two images, one file:
#   docker build --target server -t klaude-server .   the Claude Code server's runtime (no Claude Code in it)
#   docker build --target api    -t klaude-api .      the control API sidecar
#
# Neither image contains Claude Code: its licence grants no right to redistribute the binary. The server image
# carries klaude-install-claude, which the chart runs at pod start to download the pinned release, verify its
# checksum and place it on a volume both containers mount read-only at CLAUDE_DIR.
#
# Both images share: the non-root identity (UID/GID), the binary's path (KLAUDE_CLAUDE_BIN) and the ready
# script (images/server/ready.sh, installed as /usr/local/bin/klaude-ready), so "set up" has one judge.
# Both bases are the same Debian release, so the downloaded binary finds the same glibc in either container.
#
# Bases are pinned by digest; Dependabot (docker ecosystem) proposes new digests.
# Release builds pass --build-arg VERSION=<the release version>.

# The non-root identity of both images. The chart's pod security context uses the same numbers.
ARG UID=10001
ARG GID=10001
# Where the install step puts Claude Code (a volume the chart mounts at CLAUDE_DIR).
ARG CLAUDE_DIR=/opt/klaude/claude
ARG VERSION=0.0.0-dev

# ---------------------------------------------------------------------------------------------------------------
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS server

ARG UID
ARG GID
ARG CLAUDE_DIR
ARG VERSION

LABEL org.opencontainers.image.title="klaude-server" \
      org.opencontainers.image.description="Runtime for Claude Code's Remote Control server on Kubernetes (Claude Code is downloaded at pod start)" \
      org.opencontainers.image.source="https://github.com/mcurcio/klaude" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

# ca-certificates and curl: the install step's download. git: the sessions' work and their folders. jq: the scripts
# read Claude Code's JSON state and hook input with it. tini: reaps the servers' children and forwards SIGTERM.
# inotify-tools: the entrypoint waits for setup on file events.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git inotify-tools jq tini \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid "${GID}" claude \
    && useradd --uid "${UID}" --gid "${GID}" --home-dir /home/claude --create-home --shell /bin/bash claude \
    && mkdir -p "${CLAUDE_DIR}" /usr/local/share/klaude

COPY --chmod=0755 images/server/install-claude.sh /usr/local/bin/klaude-install-claude
COPY --chmod=0755 images/server/entrypoint.sh /usr/local/bin/klaude-entrypoint
COPY --chmod=0755 images/server/ready.sh /usr/local/bin/klaude-ready
COPY --chmod=0755 images/server/prepare-volumes.sh /usr/local/bin/klaude-prepare-volumes
COPY --chmod=0755 images/server/checkout.sh /usr/local/bin/klaude-checkout
COPY --chmod=0644 images/server/log-filter.awk images/server/claude-settings.json /usr/local/share/klaude/

# The installed binary is pinned by the chart; a self-update would write a different one into HOME.
# CLAUDE_CONFIG_DIR: Claude Code keeps all its state there, .claude.json included (without it that file sits in
# HOME itself). It is the conventional ~/.claude, where the chart mounts its config volume, apart from the workspace
# volume that holds the rest of the home; the API mounts the config volume and reads both files there.
ENV HOME=/home/claude \
    CLAUDE_CONFIG_DIR=/home/claude/.claude \
    DISABLE_AUTOUPDATER=1 \
    KLAUDE_CLAUDE_BIN="${CLAUDE_DIR}/bin/claude" \
    PATH="${CLAUDE_DIR}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

USER ${UID}:${GID}
WORKDIR /home/claude

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/klaude-entrypoint"]

# ---------------------------------------------------------------------------------------------------------------
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS api

ARG UID
ARG GID
ARG CLAUDE_DIR
ARG VERSION

LABEL org.opencontainers.image.title="klaude-api" \
      org.opencontainers.image.description="klaude's control API: setup status, metrics and an optional sign-in page" \
      org.opencontainers.image.source="https://github.com/mcurcio/klaude" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

# jq: the ready script reads Claude Code's JSON state with it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends jq \
    && rm -rf /var/lib/apt/lists/*

# No home: the server process has no HOME; the Claude Code home is a setting given only to its children.
RUN groupadd --gid "${GID}" claude \
    && useradd --uid "${UID}" --gid "${GID}" --home-dir /nonexistent --no-create-home \
        --shell /usr/sbin/nologin claude

COPY --chmod=0755 images/server/ready.sh /usr/local/bin/klaude-ready

# The package sits in the image's own site-packages (root-owned, read-only at run time), compiled at build time
# so nothing is written when it runs. Standard library only: nothing is pip-installed.
COPY src/klaude_api /usr/local/lib/python3.13/site-packages/klaude_api
RUN python -I -m compileall -q /usr/local/lib/python3.13/site-packages/klaude_api

ENV KLAUDE_API_READY_SCRIPT=/usr/local/bin/klaude-ready \
    KLAUDE_CLAUDE_BIN="${CLAUDE_DIR}/bin/claude"

WORKDIR /
USER ${UID}:${GID}

# -I (isolated): no user site, no PYTHON* variables, no script directory on the path; the server refuses to
# start without it.
ENTRYPOINT ["python", "-I", "-u", "-m", "klaude_api"]
