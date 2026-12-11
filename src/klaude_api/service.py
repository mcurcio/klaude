"""The sign-in application service: owns the one current attempt.

It applies events to the attempt through :func:`klaude_api.login.transition`
(the only rules), from requests (start, code) and from one supervisor thread
per attempt (link seen, process exit, a deadline), and wakes waiters on every
change. Every end of an attempt, success or not, and every start refused
because the login is there, is also signalled to the server container, which
then checks its sign-in again. It never logs the code,
the link or the CLI's output: a log line holds the attempt id and its state
change.
"""

from __future__ import annotations

import secrets
import sys
import threading
import time
from typing import TYPE_CHECKING, Final

from klaude_api.login import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    Aborted,
    CodeSubmitted,
    DeadlinePassed,
    FailureReason,
    LinkShown,
    LoginAttempt,
    LoginCode,
    LoginEvent,
    LoginState,
    ProcessExited,
    Started,
    Timeouts,
    transition,
)
from klaude_api.process import LoginProcess, LoginProcessFactory, SpawnError
from klaude_api.setup_status import SetupCheckError, SetupProbe, SetupStep
from klaude_api.terminal import find_login_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from klaude_api.setup_signal import SetupSignal

__all__ = ["AlreadyLoggedIn", "LoginService", "NotAwaitingCode", "UnknownAttempt"]

_DEFAULT_TIMEOUTS: Final = Timeouts()
# How long the supervisor waits to reap a process it has killed.
_REAP_S: Final = 5.0


class AlreadyLoggedIn(Exception):
    """ready.sh reports the login step done."""


class UnknownAttempt(Exception):
    """The id is not the current attempt's."""


class NotAwaitingCode(Exception):
    """The attempt is not waiting for a code."""

    state: LoginState

    def __init__(self, state: LoginState) -> None:
        super().__init__(f"the attempt is {state.value}, not awaiting a code")
        self.state = state


def _new_id() -> str:
    return secrets.token_urlsafe(9)


def _log_stderr(line: str) -> None:
    print(f"klaude-api: {line}", file=sys.stderr, flush=True)


class LoginService:
    """One sign-in attempt at a time, and its supervisor."""

    def __init__(  # noqa: PLR0913 - keyword-only seams for tests
        self,
        *,
        spawn: LoginProcessFactory,
        probe: SetupProbe,
        signal: SetupSignal,
        timeouts: Timeouts = _DEFAULT_TIMEOUTS,
        clock: Callable[[], float] = time.monotonic,
        new_id: Callable[[], str] = _new_id,
        log: Callable[[str], None] = _log_stderr,
    ) -> None:
        self._spawn = spawn
        self._probe = probe
        self._signal = signal
        self._timeouts = timeouts
        self._clock = clock
        self._new_id = new_id
        self._log = log
        self._changed = threading.Condition()
        # Serialises start(): its setup check runs outside the condition's lock.
        self._starting = threading.Lock()
        self._attempt = LoginAttempt.idle()
        self._process: LoginProcess | None = None

    def current(self) -> LoginAttempt:
        with self._changed:
            return self._attempt

    def start(self) -> tuple[LoginAttempt, bool]:
        """Returns (attempt, created).

        - An active attempt is returned unchanged, with created False.
        - Otherwise the previous attempt's process is waited for (up to
          _REAP_S), and probe.check() must report next_step == LOGIN, or
          the server is signalled and AlreadyLoggedIn is raised (SetupCheckError
          propagates).
        - Applies Started and spawns the process; a SpawnError, or a previous
          process still running, becomes Aborted(SPAWN_ERROR, None). Then starts one supervisor thread.
        """
        with self._starting:
            with self._changed:
                if self._attempt.state in ACTIVE_STATES:
                    return self._attempt, False
                previous = self._process
            # An ended attempt's process was killed or has exited; wait until it
            # is gone, so two CLIs never write the same home.
            previous_gone = previous is None or previous.wait(_REAP_S) is not None
            if self._probe.check().next_step is not SetupStep.LOGIN:
                # The server may still wait, having missed the signal of the attempt that wrote the login (the API
                # restarted before that attempt ended): signal again, for its own check to judge.
                self._signal.changed()
                raise AlreadyLoggedIn("the login step is done")
            with self._changed:
                attempt_id = self._new_id()
                self._apply(Started(attempt_id, self._clock()))
                if not previous_gone:
                    self._log(f"login {attempt_id} the previous attempt's process is still running")
                    return self._apply(Aborted(FailureReason.SPAWN_ERROR, None)), True
                try:
                    process = self._spawn()
                except SpawnError:
                    return self._apply(Aborted(FailureReason.SPAWN_ERROR, None)), True
                self._process = process
                attempt = self._attempt
            threading.Thread(
                target=self._supervise,
                args=(attempt_id, process),
                name=f"login-{attempt_id}",
                daemon=True,
            ).start()
            return attempt, True

    def submit_code(self, attempt_id: str, code: LoginCode) -> LoginAttempt:
        """Raises UnknownAttempt unless attempt_id is the current one, and
        NotAwaitingCode unless the state is AWAITING_CODE. Under the lock,
        applies CodeSubmitted, then proc.write_code(code)."""
        with self._changed:
            self._require_current(attempt_id)
            if self._attempt.state is not LoginState.AWAITING_CODE:
                raise NotAwaitingCode(self._attempt.state)
            attempt = self._apply(CodeSubmitted(self._clock()))
            process = self._process
            assert process is not None  # noqa: S101 - narrows the type; set before this runs
            try:
                process.write_code(code)
            except OSError:
                # The process is gone; its exit settles the attempt.
                self._log(f"login {attempt_id} code write failed")
            return attempt

    def wait_change(self, attempt_id: str, seen: LoginState, timeout_s: float) -> LoginAttempt:
        """Raises UnknownAttempt unless the attempt is current. Returns as soon
        as the state != seen, or at timeout_s, waiting on the Condition (no polling)."""
        with self._changed:
            self._require_current(attempt_id)
            self._changed.wait_for(
                lambda: self._attempt.attempt_id != attempt_id or self._attempt.state != seen,
                timeout_s,
            )
            self._require_current(attempt_id)
            return self._attempt

    def shutdown(self) -> None:
        """Kills an active process and applies Aborted(SHUTDOWN, None)."""
        with self._changed:
            if self._attempt.state not in ACTIVE_STATES:
                return
            if self._process is not None:
                self._process.kill()
            self._apply(Aborted(FailureReason.SHUTDOWN, None))

    # -- under the lock -------------------------------------------------------

    def _require_current(self, attempt_id: str) -> None:
        if self._attempt.attempt_id is None or self._attempt.attempt_id != attempt_id:
            raise UnknownAttempt("no such attempt")

    def _apply(self, event: LoginEvent) -> LoginAttempt:
        before = self._attempt
        after = transition(before, event, self._timeouts)
        self._attempt = after
        if after.state is not before.state:
            reason = f" {after.reason.value}" if after.reason is not None else ""
            self._log(f"login {after.attempt_id} {before.state.value}->{after.state.value}{reason}")
            if after.state in TERMINAL_STATES:
                # The CLI may have written or removed the login whatever the end: the server's own check judges it.
                self._signal.changed()
        self._changed.notify_all()
        return after

    def _is_current(self, attempt_id: str) -> bool:
        return self._attempt.attempt_id == attempt_id

    # -- the supervisor thread ------------------------------------------------

    def _supervise(self, attempt_id: str, process: LoginProcess) -> None:
        if self._await_link(attempt_id, process):
            self._await_exit(attempt_id, process)

    def _await_link(self, attempt_id: str, process: LoginProcess) -> bool:
        """STARTING: until a link is seen, the process exits, or the deadline.
        False when the attempt has ended here."""
        while True:
            url = find_login_url(process.output())
            with self._changed:
                if not self._is_current(attempt_id) or self._attempt.state is not LoginState.STARTING:
                    return True  # ended elsewhere (shutdown): reap below
                if url is not None:
                    self._apply(LinkShown(url, self._clock()))
                    return True
                if process.returncode is not None:
                    return True  # exited without a link: the exit settles it
                deadline = self._attempt.deadline
                assert deadline is not None  # noqa: S101 - narrows the type; set before this runs
                remaining = deadline - self._clock()
                if remaining <= 0:
                    process.kill()
                    self._apply(DeadlinePassed(process.output()))
                    break
            process.wait_output(remaining)
        process.wait(_REAP_S)
        return False

    def _await_exit(self, attempt_id: str, process: LoginProcess) -> None:
        """Until the process exits or the CURRENT deadline passes.

        A reaper thread waits for the exit and wakes the Condition, so a deadline
        that moves (a code submitted: SUBMITTING's shorter deadline) is seen at
        once, not after the wait for the old one.
        """
        exited: list[int] = []

        def reap() -> None:
            status = process.wait(None)
            assert status is not None  # noqa: S101 - wait(None) returns only on the exit
            with self._changed:
                exited.append(status)
                self._changed.notify_all()

        threading.Thread(target=reap, name=f"login-{attempt_id}-reap", daemon=True).start()
        with self._changed:
            while not exited:
                if not self._is_current(attempt_id):
                    return
                deadline = self._attempt.deadline
                if deadline is None:
                    return  # ended elsewhere (shutdown): it killed the process, the reaper reaps it
                remaining = deadline - self._clock()
                if remaining <= 0:
                    process.kill()
                    self._apply(DeadlinePassed(process.output()))
                    return
                self._changed.wait(remaining)
        status = exited[0]
        logged_in = status == 0 and self._logged_in(attempt_id)
        with self._changed:
            if self._is_current(attempt_id):
                self._apply(ProcessExited(status, logged_in, process.output()))

    def _logged_in(self, attempt_id: str) -> bool:
        try:
            return self._probe.check().next_step is not SetupStep.LOGIN
        except SetupCheckError:
            self._log(f"login {attempt_id} setup check failed")
            return False
