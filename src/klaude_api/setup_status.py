"""Whether the Claude Code server is set up, as the ready script judges it.

The ready script (klaude-ready, shared with the server image) is the one judge
of "set up": this adapter runs it and reads its exit status and its one token.
It never runs claude and never passes on the script's output: an error carries
the exit status or 'unrecognised output'.

Contract with the ready script: exit 0 prints nothing; exit 1 prints exactly
one SetupStep value and a newline; exit 2 is a bad environment. Checks run in
the order login, remote-control, workspace-trust.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from klaude_api import CLAUDE_CONFIG_DIR, ENV_WORKSPACE_DIR

if TYPE_CHECKING:
    from pathlib import Path, PurePosixPath

__all__ = ["ReadyScriptProbe", "SetupCheckError", "SetupProbe", "SetupStatus", "SetupStep"]

_CHILD_PATH: Final = "/usr/bin:/bin"
_NOT_READY: Final = 1


class SetupStep(StrEnum):
    """The next step a set-up still needs, in the ready script's order."""

    LOGIN = "login"
    REMOTE_CONTROL = "remote-control"
    WORKSPACE_TRUST = "workspace-trust"


_STEPS: Final[dict[str, SetupStep]] = {step.value: step for step in SetupStep}


@dataclass(frozen=True)
class SetupStatus:
    """The ready script's answer: the next step, or None when set up."""

    next_step: SetupStep | None

    @property
    def ready(self) -> bool:
        return self.next_step is None


class SetupCheckError(RuntimeError):
    """The script failed in a way the contract does not define. The message
    carries the exit status or 'unrecognised output', never the output itself."""


class SetupProbe(Protocol):
    """Answers whether the server is set up."""

    def check(self) -> SetupStatus: ...


class ReadyScriptProbe:
    """Runs the ready script with the Claude Code home and state directory and reads its answer."""

    def __init__(
        self,
        script: Path,
        *,
        claude_home: Path,
        claude_config_dir: Path,
        workspace_dir: PurePosixPath,
        timeout_s: float = 10.0,
    ) -> None:
        self._script = script
        self._env = {
            "HOME": str(claude_home),
            CLAUDE_CONFIG_DIR: str(claude_config_dir),
            "PATH": _CHILD_PATH,
            ENV_WORKSPACE_DIR: str(workspace_dir),
        }
        self._timeout_s = timeout_s

    def check(self) -> SetupStatus:
        """Runs ['/bin/sh', str(script)] with env exactly {HOME: str(claude_home),
        CLAUDE_CONFIG_DIR: str(claude_config_dir), PATH: '/usr/bin:/bin',
        KLAUDE_WORKSPACE_DIR: str(workspace_dir)}, cwd '/', and no stdin.

        Exit 0 -> SetupStatus(None).
        Exit 1 with stdout.strip() equal to one SetupStep value -> that step.
        Anything else (another exit status, 2 included; unknown or empty
        output on exit 1; a timeout; a script that does not start) ->
        SetupCheckError.
        """
        try:
            done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
                ["/bin/sh", str(self._script)],
                env=self._env,
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=self._timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SetupCheckError("ready script timed out") from None
        except OSError as exc:
            raise SetupCheckError(f"ready script did not start ({type(exc).__name__})") from None
        if done.returncode == 0:
            return SetupStatus(None)
        if done.returncode != _NOT_READY:
            raise SetupCheckError(f"ready script exited {done.returncode}")
        step = _STEPS.get(done.stdout.decode("utf-8", "replace").strip())
        if step is None:
            raise SetupCheckError("ready script: unrecognised output")
        return SetupStatus(step)
