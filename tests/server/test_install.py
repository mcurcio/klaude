"""klaude-install-claude, run inside the server image against a stand-in release site, and against the real one."""

import hashlib
import json
import os
import re
import subprocess
import urllib.request
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

from tests.server.conftest import (
    CLAUDE_BIN,
    CLAUDE_DIR,
    CONFIG_DIR,
    HOME,
    HOST_GATEWAY,
    RUN_VOLUME,
    SYSTEM_PATH,
    ReleaseSite,
    chart_claude_code,
    entrypoint_stop_limit,
    run,
    write_executable,
)

pytestmark = pytest.mark.docker

VERSION = "1.2.3"
BINARY = b"#!/bin/sh\necho fake claude\n"
SHA256 = hashlib.sha256(BINARY).hexdigest()
WRONG_SHA256 = "0" * 64
PLATFORMS = {"x86_64": "linux-x64", "aarch64": "linux-arm64"}
SHA_VARIABLES = {"x86_64": "KLAUDE_CLAUDE_SHA256_AMD64", "aarch64": "KLAUDE_CLAUDE_SHA256_ARM64"}
# Written as the test's own user, so the files it creates are the test's to read and remove on any host.
AS_TEST_USER = ("--user", f"{os.getuid()}:{os.getgid()}")


def install_variables(site: ReleaseSite, env: Mapping[str, str] = MappingProxyType({})) -> dict[str, str]:
    """The install step's environment for the stand-in site; env adds to (or, set to "", empties) the defaults."""
    return {
        "KLAUDE_CLAUDE_VERSION": VERSION,
        "KLAUDE_CLAUDE_SHA256_AMD64": SHA256,
        "KLAUDE_CLAUDE_SHA256_ARM64": SHA256,
        "KLAUDE_CLAUDE_DOWNLOAD_BASE_URL": site.base_url,
        **env,
    }


def install(
    image: str,
    site: ReleaseSite,
    dest: Path,
    *,
    stub_machine: Path | None = None,
    env: Mapping[str, str] = MappingProxyType({}),
) -> subprocess.CompletedProcess[str]:
    """Run the install step with dest mounted at CLAUDE_DIR; env as in install_variables."""
    variables = install_variables(site, env)
    volumes = {dest: CLAUDE_DIR}
    if stub_machine is not None:
        volumes[stub_machine] = "/stub:ro"
        variables["PATH"] = f"/stub:{SYSTEM_PATH}"
    return run(image, "klaude-install-claude", env=variables, volumes=volumes, extra=(*HOST_GATEWAY, *AS_TEST_USER))


def stub_uname(tmp_path: Path, machine: str) -> Path:
    """A directory holding a `uname` that reports this machine architecture."""
    directory = tmp_path / "stub"
    write_executable(directory / "uname", f"#!/bin/sh\necho {machine}\n")
    return directory


def serve_for_every_platform(site: ReleaseSite, body: bytes = BINARY) -> None:
    for platform in PLATFORMS.values():
        site.files[f"/releases/{VERSION}/{platform}/claude"] = body


def installed(dest: Path) -> Path:
    return dest / Path(CLAUDE_BIN).relative_to(CLAUDE_DIR)


def test_install_places_the_verified_binary(server_image: str, release_site: ReleaseSite, tmp_path: Path) -> None:
    serve_for_every_platform(release_site)

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 0, result.stderr
    binary = installed(tmp_path)
    assert binary.read_bytes() == BINARY
    assert binary.stat().st_mode & 0o777 == 0o755
    assert sorted(path.name for path in binary.parent.iterdir()) == ["claude"]


def test_install_refuses_a_checksum_mismatch(server_image: str, release_site: ReleaseSite, tmp_path: Path) -> None:
    serve_for_every_platform(release_site, b"#!/bin/sh\necho tampered\n")

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 5, result.stderr
    assert "checksum mismatch" in result.stderr
    assert list(installed(tmp_path).parent.iterdir()) == []


def test_install_retries_a_transient_failure(server_image: str, release_site: ReleaseSite, tmp_path: Path) -> None:
    serve_for_every_platform(release_site)
    for path in release_site.files:
        release_site.unavailable[path] = 1

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 0, result.stderr
    assert installed(tmp_path).read_bytes() == BINARY
    assert len(release_site.requests) == 2  # the 503, then the file


def test_install_removes_an_earlier_runs_partial_download(
    server_image: str, release_site: ReleaseSite, tmp_path: Path
) -> None:
    serve_for_every_platform(release_site)
    partial = installed(tmp_path).parent / ".claude-download.AbC123"
    partial.parent.mkdir(parents=True)
    partial.parent.chmod(0o777)
    partial.write_bytes(b"half a binary")
    partial.chmod(0o666)

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in installed(tmp_path).parent.iterdir()) == ["claude"]


def test_install_reports_a_failed_download(server_image: str, release_site: ReleaseSite, tmp_path: Path) -> None:
    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 4, result.stderr
    assert release_site.requests, "the release site was never asked"
    assert not installed(tmp_path).exists()


@pytest.mark.parametrize("machine", PLATFORMS)
def test_install_fetches_and_checks_this_machines_platform(
    server_image: str, release_site: ReleaseSite, tmp_path: Path, machine: str
) -> None:
    release_site.files[f"/releases/{VERSION}/{PLATFORMS[machine]}/claude"] = BINARY
    other_variable = next(name for arch, name in SHA_VARIABLES.items() if arch != machine)

    result = install(
        server_image,
        release_site,
        tmp_path,
        stub_machine=stub_uname(tmp_path, machine),
        env={other_variable: WRONG_SHA256},
    )

    assert result.returncode == 0, result.stderr
    assert release_site.requests == [f"/releases/{VERSION}/{PLATFORMS[machine]}/claude"]
    assert installed(tmp_path).read_bytes() == BINARY


@pytest.mark.parametrize("machine", PLATFORMS)
def test_install_requires_this_machines_checksum(
    server_image: str, release_site: ReleaseSite, tmp_path: Path, machine: str
) -> None:
    serve_for_every_platform(release_site)

    result = install(
        server_image,
        release_site,
        tmp_path,
        stub_machine=stub_uname(tmp_path, machine),
        env={SHA_VARIABLES[machine]: ""},
    )

    assert result.returncode == 2
    assert SHA_VARIABLES[machine] in result.stderr
    assert release_site.requests == []


def test_install_refuses_an_unsupported_machine(server_image: str, release_site: ReleaseSite, tmp_path: Path) -> None:
    serve_for_every_platform(release_site)

    result = install(server_image, release_site, tmp_path, stub_machine=stub_uname(tmp_path, "armv7l"))

    assert result.returncode == 3
    assert "armv7l" in result.stderr
    assert release_site.requests == []


INVALID_CONFIG = {
    "version unset": {"KLAUDE_CLAUDE_VERSION": ""},
    "version not X.Y.Z": {"KLAUDE_CLAUDE_VERSION": "latest"},
    "checksum uppercase": {"KLAUDE_CLAUDE_SHA256_AMD64": SHA256.upper(), "KLAUDE_CLAUDE_SHA256_ARM64": SHA256.upper()},
    "checksum short": {"KLAUDE_CLAUDE_SHA256_AMD64": SHA256[:-1], "KLAUDE_CLAUDE_SHA256_ARM64": SHA256[:-1]},
    "base URL unset": {"KLAUDE_CLAUDE_DOWNLOAD_BASE_URL": ""},
    "base URL trailing slash": {"KLAUDE_CLAUDE_DOWNLOAD_BASE_URL": "http://host.docker.internal/releases/"},
    "binary path relative": {"KLAUDE_CLAUDE_BIN": "bin/claude"},
}


@pytest.mark.parametrize("env", INVALID_CONFIG.values(), ids=INVALID_CONFIG.keys())
def test_install_refuses_invalid_configuration(
    server_image: str, release_site: ReleaseSite, tmp_path: Path, env: dict[str, str]
) -> None:
    serve_for_every_platform(release_site)

    result = install(server_image, release_site, tmp_path, env=env)

    assert result.returncode == 2
    assert any(name in result.stderr for name in env), result.stderr
    assert release_site.requests == []


def test_install_is_a_no_op_when_already_installed(
    server_image: str, release_site: ReleaseSite, tmp_path: Path
) -> None:
    serve_for_every_platform(release_site)
    assert install(server_image, release_site, tmp_path).returncode == 0
    release_site.stop()

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 0, result.stderr
    assert len(release_site.requests) == 1
    assert installed(tmp_path).read_bytes() == BINARY


def test_install_replaces_a_binary_with_the_wrong_checksum(
    server_image: str, release_site: ReleaseSite, tmp_path: Path
) -> None:
    serve_for_every_platform(release_site)
    write_executable(installed(tmp_path), "#!/bin/sh\necho stale\n")

    result = install(server_image, release_site, tmp_path)

    assert result.returncode == 0, result.stderr
    assert installed(tmp_path).read_bytes() == BINARY


@pytest.fixture
def emptydir(server_image: str) -> Iterator[str]:
    """A named Docker volume shaped like the chart's claude emptyDir: world-writable, with Linux file permissions.

    Not a bind mount: Docker Desktop's file sharing hides modes and owners. volume-nocopy keeps Docker from copying
    the image's CLAUDE_DIR (owner and mode included) into the volume at each mount while it is empty.
    """
    name = f"klaude-test-{uuid.uuid4().hex[:12]}"
    subprocess.run(["docker", "volume", "create", name], capture_output=True, check=True, timeout=60)
    try:
        made = run(server_image, "chmod", "0777", CLAUDE_DIR, env={}, volumes={}, extra=(*mount(name), "--user", "0"))
        assert made.returncode == 0, made.stderr
        yield name
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", name], capture_output=True, check=False, timeout=60)


def mount(volume: str, *options: str) -> tuple[str, str]:
    return ("--mount", ",".join((f"type=volume,src={volume},dst={CLAUDE_DIR},volume-nocopy", *options)))


def test_install_leaves_the_binary_runnable_by_any_uid(
    server_image: str, release_site: ReleaseSite, emptydir: str
) -> None:
    # The pod's install step writes the volume as one uid; whichever uid another container runs as, and whatever
    # umask the install step inherits, the binary must run there.
    serve_for_every_platform(release_site)
    step = run(
        server_image,
        "sh",
        "-c",
        "umask 077 && exec klaude-install-claude",
        env=install_variables(release_site),
        volumes={},
        extra=(*HOST_GATEWAY, *mount(emptydir), "--user", "10001:10001"),
    )
    assert step.returncode == 0, step.stderr

    result = run(server_image, "claude", env={}, volumes={}, extra=(*mount(emptydir, "readonly"), "--user", "10002"))

    assert result.returncode == 0, result.stderr
    assert result.stdout == "fake claude\n"


def test_install_reopens_an_installed_binary_other_uids_cannot_run(
    server_image: str, release_site: ReleaseSite, emptydir: str
) -> None:
    # The right bytes behind a 0700 directory or binary (a restarted step finding an earlier one's files) are not
    # an install: the no-op path still leaves them runnable by any uid.
    serve_for_every_platform(release_site)
    as_installer = (*HOST_GATEWAY, *mount(emptydir), "--user", "10001:10001")
    first = run(
        server_image, "klaude-install-claude", env=install_variables(release_site), volumes={}, extra=as_installer
    )
    assert first.returncode == 0, first.stderr
    closed = run(server_image, "chmod", "0700", f"{CLAUDE_DIR}/bin", CLAUDE_BIN, env={}, volumes={}, extra=as_installer)
    assert closed.returncode == 0, closed.stderr
    release_site.stop()

    again = run(
        server_image, "klaude-install-claude", env=install_variables(release_site), volumes={}, extra=as_installer
    )
    assert again.returncode == 0, again.stderr
    assert len(release_site.requests) == 1

    result = run(server_image, "claude", env={}, volumes={}, extra=(*mount(emptydir, "readonly"), "--user", "10002"))

    assert result.returncode == 0, result.stderr
    assert result.stdout == "fake claude\n"


@pytest.mark.network
def test_chart_default_checksums_match_the_manifest() -> None:
    claude_code = chart_claude_code()
    url = f"{claude_code['downloadBaseUrl']}/{claude_code['version']}/manifest.json"
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (the chart's https default)
        platforms = json.load(response)["platforms"]

    assert {
        "amd64": platforms["linux-x64"]["checksum"],
        "arm64": platforms["linux-arm64"]["checksum"],
    } == {"amd64": claude_code["amd64"], "arm64": claude_code["arm64"]}


@pytest.mark.network
def test_chart_default_installs(server_image: str, chart_default_claude: Path) -> None:
    result = run(server_image, "claude", "--version", env={}, volumes={chart_default_claude: f"{CLAUDE_DIR}:ro"})

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(chart_claude_code()["version"])


# What a stopping server may still spend once its wait for its sessions (shutdownGraceMs) has ended, in 2.1.332: three
# requests (stop the work, archive the sessions, deregister, the last one freeing the folder), each giving up after
# 10 s, and a 1.5 s pointer wait.
AFTER_SHUTDOWN_GRACE_SECONDS = 3 * 10 + 1.5


@pytest.mark.network
def test_the_entrypoint_gives_the_chart_default_claude_time_to_free_its_folder(chart_default_claude: Path) -> None:
    """A server stopping waits up to shutdownGraceMs for its sessions before it frees its folder (its environment) with
    Anthropic. Killed sooner by the entrypoint's stop_limit, it may leave the folder refused at the next start.

    The number is read from the installed Claude Code itself, so a bump that waits longer fails here. When the pattern
    is gone, find the server's wait again in the new release and update it."""
    found = re.findall(rb"shutdownGraceMs\?\?(\d+)", (chart_default_claude / "bin" / "claude").read_bytes())
    assert len(found) == 1, f"shutdownGraceMs defaults found: {found}"
    shutdown_grace_seconds = int(found[0]) / 1000

    assert entrypoint_stop_limit() >= shutdown_grace_seconds + AFTER_SHUTDOWN_GRACE_SECONDS


@pytest.mark.network
def test_the_real_claude_keeps_its_state_in_the_config_volume(server_image: str, chart_default_claude: Path) -> None:
    """With the image's CLAUDE_CONFIG_DIR, Claude Code writes .claude.json into the config volume, not the home: the
    home is read-only here, as the chart's layout makes everything outside its volumes ephemeral."""
    entry = json.dumps({"type": "http", "url": "https://mcp.example.com/mcp"})
    script = (
        f"claude mcp add-json --scope user probe '{entry}' >/dev/null"
        ' && test "$CLAUDE_CONFIG_DIR" = "$HOME/.claude"'
        ' && test ! -e "$HOME/.claude.json"'
        ' && cat "$CLAUDE_CONFIG_DIR/.claude.json"'
    )
    # The container's own /tmp, as the chart's emptyDir; the config volume at the image's CLAUDE_CONFIG_DIR.
    config_volume = ("--read-only", "--tmpfs", "/tmp", "--tmpfs", f"{HOME}/.claude:uid=10001,gid=10001")  # noqa: S108

    result = run(
        server_image,
        "sh",
        "-c",
        script,
        env={},
        volumes={chart_default_claude: f"{CLAUDE_DIR}:ro"},
        extra=config_volume,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["mcpServers"]["probe"] == json.loads(entry)


@pytest.mark.network
def test_the_real_claude_saves_its_config_under_the_lock_the_entrypoint_takes(
    server_image: str, chart_default_claude: Path
) -> None:
    """Every rename of .claude.json by the pinned CLI falls between the creation and the removal of the directory
    .claude.json.lock, the lock the entrypoint takes for its own write."""
    entry = json.dumps({"type": "http", "url": "https://mcp.example.com/mcp"})
    script = (
        'cd "$CLAUDE_CONFIG_DIR" && echo "{}" >.claude.json'
        " && { inotifywait -m -e create,delete,moved_to --format '%e %f' . >/tmp/events 2>/tmp/watch & }"
        " && until grep -q established /tmp/watch; do sleep 0.05; done"
        f" && claude mcp add-json --scope user probe '{entry}' >&2"
        " && touch end && until grep -q 'CREATE end' /tmp/events; do sleep 0.05; done"
        " && cat /tmp/events"
    )
    home = ("--tmpfs", f"{CONFIG_DIR}:uid=10001,gid=10001")

    result = run(
        server_image, "sh", "-c", script, env={}, volumes={chart_default_claude: f"{CLAUDE_DIR}:ro"}, extra=home
    )

    assert result.returncode == 0, result.stdout + result.stderr
    locked, saves = False, []
    for line in result.stdout.splitlines():
        if line.endswith(" .claude.json.lock"):
            locked = line.startswith("CREATE")
        elif line == "MOVED_TO .claude.json":
            saves.append(locked)
    assert saves, result.stdout
    assert all(saves), result.stdout


@pytest.mark.network
def test_the_real_claude_asks_to_enable_remote_control_only_without_remote_dialog_seen(
    chart_default_claude: Path,
) -> None:
    """The pinned CLI's own source, as its binary carries it: `claude remote-control` prints its one "Enable Remote
    Control?" prompt inside `if (!<config>().remoteDialogSeen) {...}`, the key the entrypoint declares.

    Read, not run: the CLI first checks with Anthropic that the signed-in account may use Remote Control, so no run
    without a real sign-in gets as far as the prompt. A Claude Code bump that renames the key or moves the prompt
    fails here; check then what the entrypoint must declare."""
    source = (chart_default_claude / "bin" / "claude").read_bytes()
    prompt = rb"Enable Remote Control\? \(y/n\) "

    assert len(re.findall(rb'\("' + prompt + rb'"\)', source)) == 1
    assert re.search(
        rb"if\(![\w$]+\(\)\.remoteDialogSeen\)\{[^\0]{0,1000}?await [\w$]+\(\"" + prompt + rb"\"\)", source
    )


@pytest.mark.network
def test_the_real_claude_is_started_by_the_sign_in_alone(server_image: str, chart_default_claude: Path) -> None:
    """The entrypoint over the real CLI, from a home holding only a made-up sign-in, with no network: the real
    `claude mcp` runs before anything is trusted, and `claude remote-control` starts and keeps the declared answers in
    the file it rewrites. It ends at the CLI's account check, which comes before both of its prompts
    and needs a real sign-in, so this does not show the prompts being skipped."""
    login = {
        "accessToken": "made-up",
        "refreshToken": "made-up",
        "expiresAt": 4102444800000,  # 2100: never refreshed
        "scopes": ["user:inference", "user:profile", "user:sessions:claude_code"],
        "subscriptionType": "max",
    }
    sign_in = json.dumps({"claudeAiOauth": login})
    servers = {"probe": {"type": "http", "url": "https://mcp.example.com/mcp"}}
    script = (
        f'mkdir -p "$CLAUDE_CONFIG_DIR" && printf %s \'{sign_in}\' >"$CLAUDE_CONFIG_DIR/.credentials.json"'
        ' && { klaude-entrypoint >&2 || true; cat "$CLAUDE_CONFIG_DIR/.claude.json"; }'
    )

    result = run(
        server_image,
        "sh",
        "-c",
        script,
        env={
            "KLAUDE_NAME": "test-server",
            "KLAUDE_MCP_SERVERS": json.dumps(servers),
        },
        volumes={chart_default_claude: f"{CLAUDE_DIR}:ro"},
        extra=("--network", "none", *RUN_VOLUME),
    )

    assert "Remote Control eligibility" in result.stderr.partition("setup complete")[2], result.stderr
    config = json.loads(result.stdout)
    assert config["remoteDialogSeen"] is True
    assert config["projects"][f"{HOME}/workspace"]["hasTrustDialogAccepted"] is True
    assert config["mcpServers"] == servers
