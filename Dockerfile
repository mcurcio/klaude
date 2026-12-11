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
# Bases and the images tools are copied from are pinned by digest; Dependabot (docker ecosystem) proposes new digests.
# gh, bd and nvm are bumped by hand (CONTRIBUTING.md).
# Release builds pass --build-arg VERSION=<the release version>.

# The non-root identity of both images. The chart's pod security context uses the same numbers.
ARG UID=10001
ARG GID=10001
# Where the install step puts Claude Code (a volume the chart mounts at CLAUDE_DIR).
ARG CLAUDE_DIR=/opt/klaude/claude
ARG VERSION=0.0.0-dev

# ---------------------------------------------------------------------------------------------------------------
# The tools of the sessions that Debian does not package, or not in a current version. Each is MIT or Apache-2.0.
FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv
# The Node that is ready to use: an LTS release (.github/dependabot.yml ignores other major versions).
FROM node:26.15.0-trixie-slim@sha256:d1bc497dd8ceb2b022365a924f667bca16d1cfe64079911ede70f426a8346818 AS node
# The Docker client. The same version as the chart's docker.image, the daemon: bump both together.
FROM docker:29.10.2-cli@sha256:04cbc2724f4e80bad1647a05ba727c85e1dc6f48a75022438d5865a593109798 AS docker

FROM scratch AS nvm
# v0.41.0
ADD https://github.com/nvm-sh/nvm.git#4e8758a801eea9479b32a904f31093e410ddaba4 /

FROM scratch AS tools-amd64
ADD --checksum=sha256:3ff57ee1d323cf8ccb836f8fa4e59b9490aec0ebf596478e90f2ddd796bbb270 \
    https://github.com/cli/cli/releases/download/v2.107.0/gh_2.107.0_linux_amd64.tar.gz /gh.tar.gz
ADD --checksum=sha256:aa15ed0645ad56ccccfb152d636c88877a3b8715c5c0c4a517da72dab0b81c5d \
    https://github.com/gastownhall/beads/releases/download/v1.4.0/beads_1.4.0_linux_amd64.tar.gz /bd.tar.gz

FROM scratch AS tools-arm64
ADD --checksum=sha256:2aa49071b5cc4665ae6f3af7d513f874fa9a648daf0aa4107f0630444ffbca1f \
    https://github.com/cli/cli/releases/download/v2.107.0/gh_2.107.0_linux_arm64.tar.gz /gh.tar.gz
ADD --checksum=sha256:aeeb3adf3bec5d6d85a682d6e45db42f674d0f874e4dd17b8cc75047dd233ad0 \
    https://github.com/gastownhall/beads/releases/download/v1.4.0/beads_1.4.0_linux_arm64.tar.gz /bd.tar.gz

FROM tools-${TARGETARCH} AS tools
# Docker Compose's NOTICE is that of the version in the docker stage.
ADD --checksum=sha256:a8c869fbda819afb8d80e0ac19bac52e766bc6c19cb38cf94f52d64c4be2aab6 \
    https://raw.githubusercontent.com/docker/cli/v29.10.2/NOTICE /docker.NOTICE
ADD --checksum=sha256:b7dca0a6b01fa7365e4892877a6321179ee343d72ee87a96cfc222141b99a1e6 \
    https://raw.githubusercontent.com/docker/compose/v5.8.1/NOTICE /docker-compose.NOTICE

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
# For the sessions: gcc g++ libc6-dev make patch pkg-config: native modules and Makefiles. python3: scripts, and node-gyp.
# openssh-client: SSH remotes. git-lfs: without it such a repository checks out pointer files (its package sets up git). ripgrep file less procps
# unzip zip xz-utils: search, inspection and archives (nvm unpacks xz).
# e2fsprogs: the chart's docker-disk step formats Docker's volume.
# From the Debian snapshot the base was made from (its sources name it), so one base digest gives the same packages.
RUN sed '/^# http:/{s/^# /URIs: /;n;d;}' /etc/apt/sources.list.d/debian.sources >/tmp/snapshot.sources \
    && grep -q '^URIs: http://snapshot.debian.org/' /tmp/snapshot.sources \
    && set -- -o Dir::Etc::sourcelist=/tmp/snapshot.sources -o Dir::Etc::sourceparts=- \
        -o Acquire::Check-Valid-Until=false -o Acquire::Retries=5 \
    && apt-get "$@" update \
    && apt-get "$@" install -y --no-install-recommends \
        ca-certificates curl git inotify-tools jq tini \
        e2fsprogs file g++ gcc git-lfs less libc6-dev make openssh-client patch pkg-config procps python3 ripgrep \
        unzip xz-utils zip \
    && rm -rf /var/lib/apt/lists/* /tmp/snapshot.sources

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
COPY --from=node /usr/local/bin/node /opt/node/bin/node
COPY --from=node /usr/local/lib/node_modules /opt/node/lib/node_modules
COPY --from=node /usr/local/include/node /opt/node/include/node
COPY --from=node /usr/local/LICENSE /usr/share/doc/node/LICENSE
COPY --from=nvm /nvm.sh /nvm-exec /opt/nvm/
COPY --from=nvm /LICENSE.md /usr/share/doc/nvm/LICENSE.md
# gh and bd, npm's commands, and the licences. npm's own configuration file: `npm install -g` writes to the home, the
# image being read-only.
RUN --mount=from=tools,target=/tools <<'EOF'
set -eu
unpacked=$(mktemp -d)
for tool in gh bd; do
    mkdir "$unpacked/$tool" "/usr/share/doc/$tool"
    tar -xzf "/tools/$tool.tar.gz" -C "$unpacked/$tool" --no-same-owner
    install -m 0755 "$(find "$unpacked/$tool" -type f -name "$tool")" "/usr/local/bin/$tool"
    install -m 0644 "$(find "$unpacked/$tool" -type f -name LICENSE)" "/usr/share/doc/$tool/LICENSE"
done
rm -rf "$unpacked"
ln -s ../lib/node_modules/npm/bin/npm-cli.js /opt/node/bin/npm
ln -s ../lib/node_modules/npm/bin/npx-cli.js /opt/node/bin/npx
echo 'prefix=${HOME}/.local' >/opt/node/lib/node_modules/npm/npmrc
for tool in uv docker docker-buildx docker-compose; do
    mkdir "/usr/share/doc/$tool"
    cp /usr/share/common-licenses/Apache-2.0 "/usr/share/doc/$tool/LICENSE"
done
for tool in docker docker-compose; do
    install -m 0644 "/tools/$tool.NOTICE" "/usr/share/doc/$tool/NOTICE"
done
EOF

# /run/klaude-setup: the entrypoint watches it while it waits for the sign-in. The chart mounts a memory volume over it;
# without one (the image run on its own) it stays empty, and a sign-in in this container still ends the wait.
RUN groupadd --gid "${GID}" claude \
    && useradd --uid "${UID}" --gid "${GID}" --home-dir /home/claude --create-home --shell /bin/bash claude \
    && mkdir -p "${CLAUDE_DIR}" /usr/local/share/klaude /run/klaude-setup

COPY --chmod=0755 images/server/install-claude.sh /usr/local/bin/klaude-install-claude
COPY --chmod=0755 images/server/entrypoint.sh /usr/local/bin/klaude-entrypoint
COPY --chmod=0755 images/server/ready.sh /usr/local/bin/klaude-ready
COPY --chmod=0755 images/server/prepare-volumes.sh /usr/local/bin/klaude-prepare-volumes
COPY --chmod=0755 images/server/checkout.sh /usr/local/bin/klaude-checkout
COPY --chmod=0644 images/server/log-filter.awk images/server/claude-settings.json images/server/bash-env.sh \
    /usr/local/share/klaude/

# The installed binary is pinned by the chart; a self-update would write a different one into HOME.
# CLAUDE_CONFIG_DIR: Claude Code keeps all its state there, .claude.json included (without it that file sits in
# HOME itself). It is the conventional ~/.claude, where the chart mounts its config volume, apart from the workspace
# volume that holds the rest of the home; the API mounts the config volume and reads both files there.
# CLAUDE_ENV_FILE: Claude Code runs this file before each of its Bash commands: nvm, and a repository's .nvmrc.
# PATH: what a session installs (~/.local/bin) goes before the image's tools, and the image's Node after all others.
ENV HOME=/home/claude \
    CLAUDE_CONFIG_DIR=/home/claude/.claude \
    CLAUDE_ENV_FILE=/usr/local/share/klaude/bash-env.sh \
    DISABLE_AUTOUPDATER=1 \
    KLAUDE_CLAUDE_BIN="${CLAUDE_DIR}/bin/claude" \
    NVM_DIR=/home/claude/.nvm \
    PATH="${CLAUDE_DIR}/bin:/home/claude/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/node/bin"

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
