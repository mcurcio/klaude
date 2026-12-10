"""ReadyScriptProbe reads the ready script's exit status and one token, strictly."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from klaude_api import CLAUDE_CONFIG_DIR, ENV_WORKSPACE_DIR
from klaude_api.setup_status import (
    ReadyScriptProbe,
    SetupCheckError,
    SetupStatus,
    SetupStep,
)

WORKSPACE = PurePosixPath("work/space")


def probe_for(tmp_path: Path, body: str, *, timeout_s: float = 10.0) -> ReadyScriptProbe:
    script = tmp_path / "ready.sh"
    script.write_text(body)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return ReadyScriptProbe(
        script, claude_home=home, claude_config_dir=home / ".claude", workspace_dir=WORKSPACE, timeout_s=timeout_s
    )


def test_exit_0_is_ready(tmp_path: Path) -> None:
    status = probe_for(tmp_path, "exit 0\n").check()
    assert status == SetupStatus(None)
    assert status.ready


@pytest.mark.parametrize("step", list(SetupStep))
def test_exit_1_names_the_step(tmp_path: Path, step: SetupStep) -> None:
    status = probe_for(tmp_path, f"echo {step.value}\nexit 1\n").check()
    assert status.next_step is step
    assert not status.ready


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("echo bogus\nexit 1\n", "unrecognised output"),
        ("exit 1\n", "unrecognised output"),
        ("echo login\necho login\nexit 1\n", "unrecognised output"),
        ("echo login\nexit 2\n", "exited 2"),
        ("echo bogus\nexit 3\n", "exited 3"),
    ],
)
def test_anything_else_is_an_error_without_the_output(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(SetupCheckError, match=message) as raised:
        probe_for(tmp_path, body).check()
    assert "bogus" not in str(raised.value)


def test_a_timeout_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(SetupCheckError, match="timed out"):
        probe_for(tmp_path, "sleep 5\n", timeout_s=0.2).check()


def test_a_script_that_cannot_start_is_an_error(tmp_path: Path) -> None:
    probe = ReadyScriptProbe(
        tmp_path / "missing" / "ready.sh",
        claude_home=tmp_path,
        claude_config_dir=tmp_path,
        workspace_dir=WORKSPACE,
        timeout_s=5.0,
    )
    with pytest.raises(SetupCheckError):
        probe.check()


def test_the_script_gets_exactly_home_config_dir_path_and_the_workspace_in_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KLAUDE_API_TEST_SENTINEL", "leak")
    record = tmp_path / "child-env"
    probe = probe_for(tmp_path, f'env > "{record}"\npwd >> "{record}"\nexit 0\n')
    assert probe.check().ready
    *env_lines, cwd = record.read_text().splitlines()
    # dash and bash add a few of their own (PWD, SHLVL, '_'); everything else came from the probe.
    shell_own = {"PWD", "OLDPWD", "SHLVL", "_"}
    env = dict(line.split("=", 1) for line in env_lines)
    given = {key: value for key, value in env.items() if key not in shell_own}
    assert given == {
        "HOME": str(tmp_path / "home"),
        CLAUDE_CONFIG_DIR: str(tmp_path / "home" / ".claude"),
        "PATH": "/usr/bin:/bin",
        ENV_WORKSPACE_DIR: str(WORKSPACE),
    }
    assert cwd == "/"
