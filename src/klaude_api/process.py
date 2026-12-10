"""The Claude Code CLI's `auth login`, run on pipes.

`auth login` is plain stdio: it prints the link and reads the code as one
line from stdin, so pipes are all it needs (no terminal, so nothing is
echoed). The child gets an environment built from nothing and runs in '/',
a directory the API container cannot write, so no project settings
load. This adapter hands the code to the CLI and keeps none of it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar, Final, Protocol

from klaude_api import CLAUDE_CONFIG_DIR

if TYPE_CHECKING:
    from pathlib import Path

    from klaude_api.login import LoginCode

__all__ = ["LoginProcess", "LoginProcessFactory", "PipeLoginProcess", "SpawnError"]

_CHILD_PATH: Final = "/usr/bin:/bin"
_KILL_GRACE_S: Final = 2.0
_READ_CHUNK: Final = 4096


class SpawnError(RuntimeError):
    """The CLI could not be started."""


class LoginProcess(Protocol):
    """A running `claude auth login`."""

    @property
    def returncode(self) -> int | None: ...

    def output(self) -> str:
        """stdout+stderr so far, decoded, bounded to the last MAX_OUTPUT_BYTES."""
        ...

    def wait_output(self, timeout_s: float) -> None:
        """Returns on new output, on exit, or at the timeout."""
        ...

    def write_code(self, code: LoginCode) -> None:
        """Writes code.value + '\\n' and flushes; stdin stays open."""
        ...

    def wait(self, timeout_s: float | None) -> int | None:
        """The exit status, or None at the timeout; a None timeout waits for the exit."""
        ...

    def kill(self) -> None:
        """SIGTERM to the process group, SIGKILL to the group after 2 s; idempotent."""
        ...


LoginProcessFactory = Callable[[], LoginProcess]  # raises SpawnError


class PipeLoginProcess:
    """A :class:`LoginProcess` on pipes, its output drained by a daemon thread.

    "New output" for :meth:`wait_output` means output that :meth:`output` has
    not returned yet, so output that arrives between the two calls is never
    missed. :meth:`kill` does not block: the SIGKILL comes from a timer.
    """

    MAX_OUTPUT_BYTES: ClassVar[int] = 65536

    def __init__(self, popen: subprocess.Popen[bytes]) -> None:
        self._popen = popen
        self._changed = threading.Condition()
        self._buffer = bytearray()
        self._received = 0  # bytes ever read
        self._returned = 0  # _received at the last output()
        self._eof = False
        self._killed = False
        threading.Thread(target=self._drain, name="claude-output", daemon=True).start()

    @classmethod
    def spawn(
        cls, claude_bin: Path, *, claude_home: Path, claude_config_dir: Path, email: str | None = None
    ) -> PipeLoginProcess:
        """argv [str(claude_bin), 'auth', 'login'], plus ['--email', email] when
        one is given (the CLI adds it to the link as login_hint); stdin PIPE, stdout PIPE,
        stderr STDOUT; start_new_session=True, close_fds=True, cwd '/'.

        The env is built from nothing: HOME=claude_home,
        CLAUDE_CONFIG_DIR=claude_config_dir (where the CLI writes the login), PATH='/usr/bin:/bin',
        LANG='C.UTF-8', TERM='dumb', DISABLE_AUTOUPDATER='1'.
        A daemon reader thread drains stdout and notifies a Condition.
        Raises SpawnError (OSError wrapped) when the binary cannot start.
        """
        env = {
            "HOME": str(claude_home),
            CLAUDE_CONFIG_DIR: str(claude_config_dir),
            "PATH": _CHILD_PATH,
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            # The API image does not set it (the server image does): without
            # it the CLI would update itself into the home.
            "DISABLE_AUTOUPDATER": "1",
        }
        argv = [str(claude_bin), "auth", "login"]
        if email is not None:
            argv += ["--email", email]
        try:
            popen = subprocess.Popen(  # noqa: S603 - a fixed argv from settings, no shell
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
                cwd="/",
                env=env,
            )
        except OSError as exc:
            raise SpawnError(f"the CLI did not start ({type(exc).__name__})") from exc
        return cls(popen)

    def _drain(self) -> None:
        stdout = self._popen.stdout
        assert stdout is not None  # noqa: S101 - narrows the type; set before this runs
        fd = stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, _READ_CHUNK)
            except OSError:
                chunk = b""
            with self._changed:
                if not chunk:
                    self._eof = True
                    stdout.close()
                    self._changed.notify_all()
                    return
                self._buffer += chunk
                self._received += len(chunk)
                overflow = len(self._buffer) - self.MAX_OUTPUT_BYTES
                if overflow > 0:
                    del self._buffer[:overflow]
                self._changed.notify_all()

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    def output(self) -> str:
        with self._changed:
            self._returned = self._received
            return self._buffer.decode("utf-8", "replace")

    def wait_output(self, timeout_s: float) -> None:
        end = time.monotonic() + timeout_s
        with self._changed:
            self._changed.wait_for(lambda: self._received > self._returned or self._eof, timeout_s)
            fresh = self._received > self._returned
        if not fresh:
            # At end of output, the next event is the exit: wait for it, not
            # in a loop that would spin on the closed pipe.
            self.wait(end - time.monotonic())

    def write_code(self, code: LoginCode) -> None:
        stdin = self._popen.stdin
        assert stdin is not None  # noqa: S101 - narrows the type; set before this runs
        with self._changed:
            if stdin.closed:
                raise BrokenPipeError("the CLI has exited")
            stdin.write((code.value + "\n").encode("ascii"))
            stdin.flush()

    def wait(self, timeout_s: float | None) -> int | None:
        try:
            status = self._popen.wait(None if timeout_s is None else max(timeout_s, 0.0))
        except subprocess.TimeoutExpired:
            return None
        # The process is gone: nothing more can be written to it.
        stdin = self._popen.stdin
        assert stdin is not None  # noqa: S101 - narrows the type; set before this runs
        with self._changed:
            if not stdin.closed:
                with contextlib.suppress(OSError):  # a broken pipe's unflushed bytes
                    stdin.close()
        return status

    def kill(self) -> None:
        with self._changed:
            if self._killed:
                return
            self._killed = True
        self._signal_group(signal.SIGTERM)
        timer = threading.Timer(_KILL_GRACE_S, self._kill_hard)
        timer.daemon = True
        timer.start()

    def _kill_hard(self) -> None:
        # The whole group, even when the leader has gone: a child it started
        # may have ignored the SIGTERM.
        self._signal_group(signal.SIGKILL)

    def _signal_group(self, sig: signal.Signals) -> None:
        # start_new_session made the child its own process group leader.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._popen.pid, sig)
