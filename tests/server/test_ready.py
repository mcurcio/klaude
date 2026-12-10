"""klaude-ready, run inside the server image against a home signed in or not."""

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.server.conftest import HOME, run

pytestmark = pytest.mark.docker

SIGNED_IN = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}

# (credentials file, exit status, stdout). A str is written verbatim, a dict as JSON, None is absent.
type FileState = Mapping[str, object] | str | None
CASES: dict[str, tuple[FileState, int, str]] = {
    "fresh home": (None, 1, "login\n"),
    "signed in": (SIGNED_IN, 0, ""),
    "empty refresh token": ({"claudeAiOauth": {"refreshToken": ""}}, 1, "login\n"),
    "refresh token not a string": ({"claudeAiOauth": {"refreshToken": 1}}, 1, "login\n"),
    "malformed credentials": ("{not json", 1, "login\n"),
    "credentials not an object": ("[]", 1, "login\n"),
}


def make_home(root: Path, credentials: FileState) -> Path:
    """A home the image's user can read through a read-only mount, its config directory at .claude (the image's
    CLAUDE_CONFIG_DIR), holding the sign-in."""
    home = root / "home"
    (home / ".claude").mkdir(parents=True)
    if credentials is not None:
        path = home / ".claude" / ".credentials.json"
        path.write_text(credentials if isinstance(credentials, str) else json.dumps(credentials))
        path.chmod(0o644)
    for directory in (home, home / ".claude"):
        directory.chmod(0o755)
    return home


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_ready_judges_the_sign_in_alone(server_image: str, tmp_path: Path, case: tuple[FileState, int, str]) -> None:
    credentials, status, stdout = case
    home = make_home(tmp_path, credentials)

    result = run(server_image, "klaude-ready", env={}, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (status, stdout), result.stderr


@pytest.mark.parametrize("config_dir", ["home/.claude", ""], ids=["relative", "empty"])
def test_ready_refuses_an_invalid_config_dir(server_image: str, tmp_path: Path, config_dir: str) -> None:
    home = make_home(tmp_path, SIGNED_IN)

    result = run(server_image, "klaude-ready", env={"CLAUDE_CONFIG_DIR": config_dir}, volumes={home: f"{HOME}:ro"})

    assert (result.returncode, result.stdout) == (2, "")
    assert "CLAUDE_CONFIG_DIR" in result.stderr


def test_ready_follows_claude_config_dir(server_image: str, tmp_path: Path) -> None:
    home = make_home(tmp_path, None)
    elsewhere = make_home(tmp_path / "elsewhere", SIGNED_IN) / ".claude"
    env = {"CLAUDE_CONFIG_DIR": "/state"}

    result = run(server_image, "klaude-ready", env=env, volumes={home: f"{HOME}:ro", elsewhere: "/state:ro"})

    assert (result.returncode, result.stdout) == (0, ""), result.stderr
