"""The server's entry point: `python -I -m klaude_api`.

Refuses to start in an interpreter that would load code from outside the
image (the Claude Code home is writable by the server's sessions), then reads
the settings, wires the probe, the sign-in service (only when enabled), the v1
routes and the metrics route, and serves them on their two ports. Exit 2 on a
bad start; exit 0 on SIGTERM, after any sign-in process is stopped.
"""

from __future__ import annotations

import functools
import os
import signal
import sys
from typing import TYPE_CHECKING, NoReturn, Protocol

from klaude_api.metrics import metrics_routes
from klaude_api.process import PipeLoginProcess
from klaude_api.repository_status import DirectoryRepositoryStatusSource
from klaude_api.routes import v1_routes
from klaude_api.service import LoginService
from klaude_api.settings import Settings, SettingsError
from klaude_api.setup_signal import DirectorySetupSignal
from klaude_api.setup_status import ReadyScriptProbe
from klaude_api.web import Router, serve

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import FrameType

__all__ = ["InterpreterNotIsolated", "IsolationFlags", "main", "require_isolated"]

_BAD_START = 2


class InterpreterNotIsolated(RuntimeError):
    """The interpreter would load code from paths outside the image (user site,
    PYTHON* env, script dir)."""


class IsolationFlags(Protocol):
    @property
    def isolated(self) -> int: ...

    @property
    def no_user_site(self) -> int: ...

    @property
    def safe_path(self) -> bool: ...


def require_isolated(flags: IsolationFlags) -> None:
    """Raises InterpreterNotIsolated unless isolated == 1, no_user_site == 1 and safe_path."""
    if flags.isolated != 1 or flags.no_user_site != 1 or not flags.safe_path:
        raise InterpreterNotIsolated("the interpreter is not isolated: run it as python -I")


def _log(line: str) -> None:
    print(f"klaude-api: {line}", file=sys.stderr, flush=True)


def main(environ: Mapping[str, str] | None = None, flags: IsolationFlags | None = None) -> NoReturn:
    """Runs require_isolated(sys.flags when None) first. On failure: its
    message on stderr and exit 2, before any setting is read.

    Then Settings.from_env(os.environ when None); a SettingsError exits 2 with its message.
    Then builds ReadyScriptProbe(settings.ready_script, claude_config_dir=...)
    and, ONLY when settings.sign_in is set, a LoginService spawning
    PipeLoginProcess.spawn(sign_in.claude_bin, email=..., claude_home=..., claude_config_dir=...)
    that signals each attempt's end through DirectorySetupSignal(settings.setup_signal_dir),
    which is also signalled once before serving;
    with sign-in off no service and no spawn callable exist. Serves the v1
    routes on settings.port and the metrics route on settings.metrics_port
    (with the repositories' metrics only when settings.repository_status_dir is set),
    both answering only a Host on loopback or in settings.allowed_hosts;
    an OSError from binding exits 2 with 'cannot listen (<type>)'.
    On SIGTERM: service.shutdown() when a service exists, then exit 0.
    """
    try:
        require_isolated(sys.flags if flags is None else flags)
    except InterpreterNotIsolated as exc:
        _log(str(exc))
        sys.exit(_BAD_START)
    try:
        settings = Settings.from_env(os.environ if environ is None else environ)
    except SettingsError as exc:
        _log(str(exc))
        sys.exit(_BAD_START)

    probe = ReadyScriptProbe(settings.ready_script, claude_config_dir=settings.claude_config_dir)
    repositories = (
        None
        if settings.repository_status_dir is None
        else DirectoryRepositoryStatusSource(settings.repository_status_dir)
    )
    service: LoginService | None = None
    if settings.sign_in is not None:
        setup_signal = DirectorySetupSignal(settings.setup_signal_dir, log=_log)
        # Once at the start: a restart may have cut short an attempt whose CLI had already written the login, before
        # its end was signalled. The server's own check judges, so a signal too many costs one check.
        setup_signal.changed()
        service = LoginService(
            spawn=functools.partial(
                PipeLoginProcess.spawn,
                settings.sign_in.claude_bin,
                email=settings.sign_in.email,
                claude_home=settings.claude_home,
                claude_config_dir=settings.claude_config_dir,
            ),
            probe=probe,
            signal=setup_signal,
            log=_log,
        )

    def on_sigterm(_signum: int, _frame: FrameType | None) -> None:
        if service is not None:
            service.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_sigterm)
    _log("starting, sign-in " + ("disabled" if service is None else "enabled"))
    try:
        serve(
            [
                (Router(v1_routes(probe, service)), settings.port),
                (Router(metrics_routes(probe, repositories)), settings.metrics_port),
            ],
            allowed_hosts=settings.allowed_hosts,
            log=_log,
        )
    except OSError as exc:
        _log(f"cannot listen ({type(exc).__name__})")
        sys.exit(_BAD_START)


if __name__ == "__main__":
    main()
