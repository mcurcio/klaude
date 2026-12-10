"""Shared fixtures for the server image's tests: every script runs inside the built image, never on the host."""

import os
import subprocess
import threading
from collections.abc import Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
VALUES = REPO_ROOT / "charts" / "klaude" / "values.yaml"
HOME = "/home/claude"
# The image's CLAUDE_CONFIG_DIR, where the chart mounts the config volume: Claude Code's state, .claude.json included.
CONFIG_DIR = f"{HOME}/.claude"
CLAUDE_DIR = "/opt/klaude/claude"
CLAUDE_BIN = f"{CLAUDE_DIR}/bin/claude"
# The image's PATH after its first entry (the installed Claude Code), for tests that put a stub directory first.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Lets a container reach a server on the test host (Docker Desktop and Linux alike).
HOST_GATEWAY = ("--add-host", "host.docker.internal:host-gateway")

# A stand-in for Claude Code: records each call as a JSON line {"cwd", "argv"} in $HOME/calls.log, and for
# `remote-control` stays running like the real server.
STUB_CLAUDE = """#!/bin/sh
jq -nc --arg cwd "$PWD" '{cwd: $cwd, argv: $ARGS.positional}' --args -- "$@" >>"$HOME/calls.log"
if [ "${1:-}" = remote-control ]; then
    exec sleep 3600
fi
"""


@pytest.fixture(scope="session")
def server_image() -> str:
    """The server image under test: KLAUDE_SERVER_IMAGE, else built from this checkout once per session."""
    image = os.environ.get("KLAUDE_SERVER_IMAGE")
    if image:
        return image
    image = "klaude-server:test"
    subprocess.run(["docker", "build", "--target", "server", "-t", image, "."], cwd=REPO_ROOT, check=True)
    return image


def run(
    image: str,
    *argv: str,
    env: Mapping[str, str],
    volumes: Mapping[Path, str],
    extra: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    """`docker run --rm` the image (through its tini entrypoint) with argv as the command; never raises on exit."""
    command = ["docker", "run", "--rm"]
    for name, value in env.items():
        command += ["-e", f"{name}={value}"]
    for host_path, container_path in volumes.items():
        command += ["-v", f"{host_path}:{container_path}"]
    command += [*extra, image, *argv]
    return subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)


def write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)
    return path


@pytest.fixture
def stub_claude_dir(tmp_path: Path) -> Path:
    """A directory to mount at CLAUDE_DIR, holding the stub `claude` at bin/claude."""
    directory = tmp_path / "claude-dir"
    write_executable(directory / "bin" / "claude", STUB_CLAUDE)
    directory.chmod(0o755)
    (directory / "bin").chmod(0o755)
    return directory


def chart_claude_code() -> dict[str, str]:
    """The chart's default claudeCode values: the one home of the tested Claude Code version."""
    values = yaml.safe_load(VALUES.read_text())["claudeCode"]
    return {
        "version": str(values["version"]),
        "amd64": str(values["sha256"]["amd64"]),
        "arm64": str(values["sha256"]["arm64"]),
        "downloadBaseUrl": str(values["downloadBaseUrl"]),
    }


class ReleaseSite:
    """A stand-in for Claude Code's release site on the test host: serves `files` by URL path, records requests.

    `unavailable` counts, per path, the requests still to answer 503 before the file is served.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.unavailable: dict[str, int] = {}
        self.requests: list[str] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requests.append(self.path)
                if site.unavailable.get(self.path, 0) > 0:
                    site.unavailable[self.path] -= 1
                    self.send_error(503)
                    return
                body = site.files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        # Every interface: a container reaches the host through the Docker bridge, not loopback.
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://host.docker.internal:{self._server.server_port}/releases"
        self._stopped = False

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def release_site() -> Iterator[ReleaseSite]:
    site = ReleaseSite()
    yield site
    site.stop()
