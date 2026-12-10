"""klaude-ready, run inside the server image against a home in each setup state."""

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.server.conftest import HOME, run

pytestmark = pytest.mark.docker

WORKSPACE = "workspace"
SIGNED_IN = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}
TRUSTED = {"projects": {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": True}}}
ALL_DONE = {"remoteDialogSeen": True, **TRUSTED}

# (credentials file, config file, exit status, stdout). A str is written verbatim, a dict as JSON, None is absent.
type FileState = Mapping[str, object] | str | None
CASES: dict[str, tuple[FileState, FileState, int, str]] = {
    "fresh home": (None, None, 1, "login\n"),
    "signed in only": (SIGNED_IN, None, 1, "remote-control\n"),
    "signed in, remote control enabled": (SIGNED_IN, {"remoteDialogSeen": True}, 1, "workspace-trust\n"),
    "all done": (SIGNED_IN, ALL_DONE, 0, ""),
    "empty refresh token": ({"claudeAiOauth": {"refreshToken": ""}}, ALL_DONE, 1, "login\n"),
    "refresh token not a string": ({"claudeAiOauth": {"refreshToken": 1}}, ALL_DONE, 1, "login\n"),
    "malformed credentials": ("{not json", ALL_DONE, 1, "login\n"),
    "credentials not an object": ("[]", ALL_DONE, 1, "login\n"),
    "malformed config": (SIGNED_IN, "{not json", 1, "remote-control\n"),
    "remote control declined": (SIGNED_IN, {"remoteDialogSeen": False, **TRUSTED}, 1, "remote-control\n"),
    "trust for another directory": (
        SIGNED_IN,
        {"remoteDialogSeen": True, "projects": {f"{HOME}/other": {"hasTrustDialogAccepted": True}}},
        1,
        "workspace-trust\n",
    ),
    "trust declined": (
        SIGNED_IN,
        {"remoteDialogSeen": True, "projects": {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": False}}},
        1,
        "workspace-trust\n",
    ),
}


def make_home(root: Path, credentials: FileState, config: FileState) -> Path:
    """A home the image's user can read through a read-only mount, its config directory at .claude (the image's
    CLAUDE_CONFIG_DIR): the sign-in and .claude.json both there."""
    home = root / "home"
    (home / ".claude").mkdir(parents=True)
    for path, content in (
        (home / ".claude" / ".credentials.json", credentials),
        (home / ".claude" / ".claude.json", config),
    ):
        if content is None:
            continue
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        path.chmod(0o644)
    for directory in (home, home / ".claude"):
        directory.chmod(0o755)
    return home


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_ready_reports_the_first_step_not_done(
    server_image: str, tmp_path: Path, case: tuple[FileState, FileState, int, str]
) -> None:
    credentials, config, status, stdout = case
    home = make_home(tmp_path, credentials, config)

    result = run(server_image, "klaude-ready", env={"KLAUDE_WORKSPACE_DIR": WORKSPACE}, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (status, stdout), result.stderr


@pytest.mark.parametrize("workspace", ["projects/klaude", "a.b/_c-d"])
def test_ready_accepts_nested_workspaces(server_image: str, tmp_path: Path, workspace: str) -> None:
    config = {"remoteDialogSeen": True, "projects": {f"{HOME}/{workspace}": {"hasTrustDialogAccepted": True}}}
    home = make_home(tmp_path, SIGNED_IN, config)

    result = run(server_image, "klaude-ready", env={"KLAUDE_WORKSPACE_DIR": workspace}, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (0, ""), result.stderr


INVALID_ENV: dict[str, dict[str, str]] = {
    "workspace unset": {},
    "workspace empty": {"KLAUDE_WORKSPACE_DIR": ""},
    "parent directory": {"KLAUDE_WORKSPACE_DIR": "../x"},
    "dot segment inside": {"KLAUDE_WORKSPACE_DIR": "a/../b"},
    "absolute": {"KLAUDE_WORKSPACE_DIR": "/workspace"},
    "trailing slash": {"KLAUDE_WORKSPACE_DIR": "workspace/"},
    "empty segment": {"KLAUDE_WORKSPACE_DIR": "a//b"},
    "newline": {"KLAUDE_WORKSPACE_DIR": "a\nb"},
    "home relative": {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "HOME": "home"},
    "config dir relative": {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "CLAUDE_CONFIG_DIR": "home/.claude"},
    "config dir empty": {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "CLAUDE_CONFIG_DIR": ""},
}


@pytest.mark.parametrize("env", INVALID_ENV.values(), ids=INVALID_ENV.keys())
def test_ready_refuses_an_invalid_environment(server_image: str, tmp_path: Path, env: dict[str, str]) -> None:
    home = make_home(tmp_path, SIGNED_IN, ALL_DONE)

    result = run(server_image, "klaude-ready", env=env, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (2, "")
    variable = next((name for name in ("HOME", "CLAUDE_CONFIG_DIR") if name in env), "KLAUDE_WORKSPACE_DIR")
    assert variable in result.stderr


def test_ready_reads_the_config_directory_not_the_home(server_image: str, tmp_path: Path) -> None:
    """A .claude.json directly in the home (where Claude Code keeps it without CLAUDE_CONFIG_DIR) is not the one."""
    home = make_home(tmp_path, SIGNED_IN, None)
    (home / ".claude.json").write_text(json.dumps(ALL_DONE))
    (home / ".claude.json").chmod(0o644)

    result = run(server_image, "klaude-ready", env={"KLAUDE_WORKSPACE_DIR": WORKSPACE}, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (1, "remote-control\n"), result.stderr


def test_ready_follows_claude_config_dir(server_image: str, tmp_path: Path) -> None:
    home = make_home(tmp_path, None, None)
    elsewhere = make_home(tmp_path / "elsewhere", SIGNED_IN, ALL_DONE) / ".claude"
    env = {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "CLAUDE_CONFIG_DIR": "/state"}

    result = run(server_image, "klaude-ready", env=env, volumes={home: f"{HOME}:ro", elsewhere: "/state:ro"})

    assert (result.returncode, result.stdout) == (0, ""), result.stderr
