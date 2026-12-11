"""LoginService runs one attempt at a time over a fake process and probe."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest

from klaude_api.login import FailureReason, LoginCode, LoginState, Timeouts
from klaude_api.process import LoginProcess, SpawnError
from klaude_api.service import AlreadyLoggedIn, LoginService, NotAwaitingCode, UnknownAttempt
from klaude_api.setup_status import SetupCheckError, SetupStatus, SetupStep
from tests.api.fake_claude import EXPECTED_CODE, LOGIN_URL, SCREEN

if TYPE_CHECKING:
    from collections.abc import Iterator

WAIT_S = 5.0
FAST = Timeouts(start_s=WAIT_S, code_s=WAIT_S, submit_s=WAIT_S)


class FakeProcess:
    """An in-memory LoginProcess the test drives."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._output = ""
        self._returned = 0
        self._status: int | None = None
        self.kills = 0
        self.codes_written = 0
        self.ignore_kill = False  # a CLI that ignores SIGTERM

    def emit(self, text: str) -> None:
        with self._changed:
            self._output += text
            self._changed.notify_all()

    def exit(self, status: int) -> None:
        with self._changed:
            if self._status is None:
                self._status = status
            self._changed.notify_all()

    @property
    def returncode(self) -> int | None:
        with self._changed:
            return self._status

    def output(self) -> str:
        with self._changed:
            self._returned = len(self._output)
            return self._output

    def wait_output(self, timeout_s: float) -> None:
        with self._changed:
            self._changed.wait_for(lambda: len(self._output) > self._returned or self._status is not None, timeout_s)

    def write_code(self, code: LoginCode) -> None:
        self.codes_written += 1

    def wait(self, timeout_s: float | None) -> int | None:
        with self._changed:
            self._changed.wait_for(lambda: self._status is not None, None if timeout_s is None else max(timeout_s, 0.0))
            return self._status

    def kill(self) -> None:
        self.kills += 1
        if not self.ignore_kill:
            self.exit(-15)


class FakeProbe:
    def __init__(self, step: SetupStep | None = SetupStep.LOGIN) -> None:
        self.step = step
        self.fail = False
        self.checks = 0

    def check(self) -> SetupStatus:
        self.checks += 1
        if self.fail:
            raise SetupCheckError("ready script exited 2")
        return SetupStatus(self.step)


class RecordingSignal:
    """Records each signal with the attempt's state at that moment."""

    def __init__(self) -> None:
        self.service: LoginService | None = None
        self.seen: list[LoginState] = []

    def changed(self) -> None:
        assert self.service is not None
        # Called after the change (under the service's reentrant lock): the attempt is already in its new state.
        self.seen.append(self.service.current().state)


class Harness:
    def __init__(self, timeouts: Timeouts = FAST) -> None:
        self.probe = FakeProbe()
        self.processes: list[FakeProcess] = []
        self.lines: list[str] = []
        self.signal = RecordingSignal()
        self.service = LoginService(
            spawn=self._spawn, probe=self.probe, signal=self.signal, timeouts=timeouts, log=self.lines.append
        )
        self.signal.service = self.service

    def _spawn(self) -> LoginProcess:
        process = FakeProcess()
        self.processes.append(process)
        return process

    def until(self, attempt_id: str, state: LoginState) -> None:
        end = time.monotonic() + WAIT_S
        current = self.service.current()
        while current.state is not state and time.monotonic() < end:
            current = self.service.wait_change(attempt_id, current.state, end - time.monotonic())
        assert current.state is state, f"{current.state} != {state}"

    def awaiting_code(self) -> tuple[str, FakeProcess]:
        attempt, created = self.service.start()
        assert created
        assert attempt.attempt_id is not None
        self.processes[-1].emit(SCREEN)
        self.until(attempt.attempt_id, LoginState.AWAITING_CODE)
        return attempt.attempt_id, self.processes[-1]


@pytest.fixture
def harness() -> Iterator[Harness]:
    h = Harness()
    yield h
    h.service.shutdown()


def test_the_link_is_shown(harness: Harness) -> None:
    _, _ = harness.awaiting_code()
    assert harness.service.current().url == LOGIN_URL


def test_a_second_start_returns_the_same_attempt(harness: Harness) -> None:
    first, created = harness.service.start()
    again, created_again = harness.service.start()
    assert created
    assert not created_again
    assert again.attempt_id == first.attempt_id
    assert len(harness.processes) == 1


def test_start_while_signed_in_is_refused(harness: Harness) -> None:
    harness.probe.step = None
    with pytest.raises(AlreadyLoggedIn):
        harness.service.start()
    assert harness.processes == []


def test_a_spawn_error_fails_the_attempt() -> None:
    def broken() -> LoginProcess:
        raise SpawnError("the CLI did not start (FileNotFoundError)")

    signal = RecordingSignal()
    service = LoginService(spawn=broken, probe=FakeProbe(), signal=signal, timeouts=FAST, log=lambda _: None)
    signal.service = service
    attempt, created = service.start()
    assert created
    assert attempt.state is LoginState.FAILED
    assert attempt.reason is FailureReason.SPAWN_ERROR
    assert signal.seen == [LoginState.FAILED]


def test_no_code_before_the_deadline_expires_and_kills() -> None:
    h = Harness(Timeouts(start_s=WAIT_S, code_s=0.2, submit_s=WAIT_S))
    attempt_id, process = h.awaiting_code()
    h.until(attempt_id, LoginState.EXPIRED)
    assert process.kills == 1
    with pytest.raises(NotAwaitingCode) as raised:
        h.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    assert raised.value.state is LoginState.EXPIRED


def test_a_cli_still_running_after_the_code_times_out_at_submit_s() -> None:
    # The code deadline is far beyond the test's wait: the attempt must end at
    # the SUBMITTING deadline, not the AWAITING_CODE one it replaced.
    h = Harness(Timeouts(start_s=WAIT_S, code_s=600.0, submit_s=0.2))
    attempt_id, process = h.awaiting_code()
    h.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    h.until(attempt_id, LoginState.FAILED)
    assert h.service.current().reason is FailureReason.TIMEOUT
    assert process.kills == 1


def test_a_new_attempt_waits_until_the_last_process_is_gone() -> None:
    h = Harness(Timeouts(start_s=WAIT_S, code_s=0.2, submit_s=WAIT_S))
    attempt_id, process = h.awaiting_code()
    process.ignore_kill = True
    h.until(attempt_id, LoginState.EXPIRED)
    starter = threading.Thread(target=h.service.start)
    starter.start()
    starter.join(0.3)
    assert len(h.processes) == 1, "a second CLI started while the first still ran"
    process.exit(-9)
    starter.join(WAIT_S)
    assert len(h.processes) == 2
    h.service.shutdown()


def test_no_link_before_the_deadline_fails_no_link() -> None:
    h = Harness(Timeouts(start_s=0.2, code_s=WAIT_S, submit_s=WAIT_S))
    attempt, _ = h.service.start()
    assert attempt.attempt_id is not None
    h.processes[-1].emit("Error: something\n")
    h.until(attempt.attempt_id, LoginState.FAILED)
    current = h.service.current()
    assert current.reason is FailureReason.NO_LINK
    assert current.detail == "Error: something\n"
    assert h.processes[-1].kills == 1


def test_an_exit_without_a_link_fails_exited(harness: Harness) -> None:
    attempt, _ = harness.service.start()
    assert attempt.attempt_id is not None
    harness.processes[-1].emit("boom\n")
    harness.processes[-1].exit(1)
    harness.until(attempt.attempt_id, LoginState.FAILED)
    current = harness.service.current()
    assert current.reason is FailureReason.EXITED
    assert current.exit_status == 1


def test_exit_0_with_the_probe_signed_in_succeeds(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    assert process.codes_written == 1
    harness.probe.step = None
    process.exit(0)
    harness.until(attempt_id, LoginState.SUCCEEDED)


def test_exit_0_with_the_probe_still_at_login_fails(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    process.exit(0)
    harness.until(attempt_id, LoginState.FAILED)
    assert harness.service.current().reason is FailureReason.STILL_LOGGED_OUT


def test_exit_0_with_the_probe_failing_fails_still_logged_out(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    harness.probe.fail = True
    process.exit(0)
    harness.until(attempt_id, LoginState.FAILED)
    assert harness.service.current().reason is FailureReason.STILL_LOGGED_OUT
    assert f"login {attempt_id} setup check failed" in harness.lines


def test_wait_change_returns_on_the_change_not_the_timeout(harness: Harness) -> None:
    attempt, _ = harness.service.start()
    assert attempt.attempt_id is not None
    threading.Timer(0.1, harness.processes[-1].emit, args=(SCREEN,)).start()
    started = time.monotonic()
    seen = harness.service.wait_change(attempt.attempt_id, LoginState.STARTING, 30.0)
    assert seen.state is LoginState.AWAITING_CODE
    assert time.monotonic() - started < 5.0


def test_wait_change_times_out_unchanged(harness: Harness) -> None:
    attempt_id, _ = harness.awaiting_code()
    seen = harness.service.wait_change(attempt_id, LoginState.AWAITING_CODE, 0.05)
    assert seen.state is LoginState.AWAITING_CODE


def test_an_unknown_attempt_is_refused(harness: Harness) -> None:
    with pytest.raises(UnknownAttempt):
        harness.service.wait_change("nope", LoginState.IDLE, 0.01)
    harness.awaiting_code()
    with pytest.raises(UnknownAttempt):
        harness.service.submit_code("nope", LoginCode.parse(EXPECTED_CODE))


def test_shutdown_kills_and_fails(harness: Harness) -> None:
    _, process = harness.awaiting_code()
    harness.service.shutdown()
    current = harness.service.current()
    assert current.state is LoginState.FAILED
    assert current.reason is FailureReason.SHUTDOWN
    assert process.kills == 1


def test_a_new_attempt_after_an_end(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    process.exit(1)
    harness.until(attempt_id, LoginState.FAILED)
    again, created = harness.service.start()
    assert created
    assert again.attempt_id != attempt_id


def test_log_lines_hold_no_link_code_or_output(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    process.emit("Login failed: secret-ish detail\n")
    process.exit(1)
    harness.until(attempt_id, LoginState.FAILED)
    assert harness.lines
    for line in harness.lines:
        assert "oauth" not in line
        assert EXPECTED_CODE not in line
        assert "secret-ish" not in line
        assert line.startswith(f"login {attempt_id} ")


# --- the signal to the server: once at every end, never before ------------------------------


def test_a_success_signals_the_server_once(harness: Harness) -> None:
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    assert harness.signal.seen == []
    harness.probe.step = None
    process.exit(0)
    harness.until(attempt_id, LoginState.SUCCEEDED)
    assert harness.signal.seen == [LoginState.SUCCEEDED]


def test_a_failure_signals_the_server_once(harness: Harness) -> None:
    """The CLI may have written the login before it failed: the server judges it."""
    attempt_id, process = harness.awaiting_code()
    harness.service.submit_code(attempt_id, LoginCode.parse(EXPECTED_CODE))
    process.exit(1)
    harness.until(attempt_id, LoginState.FAILED)
    process.exit(1)
    assert harness.signal.seen == [LoginState.FAILED]


def test_a_start_refused_because_signed_in_signals_the_server(harness: Harness) -> None:
    """The login is there with no attempt ending here (the API restarted after the CLI wrote it): a new start is
    refused, and the server, which may have missed that attempt's signal, is told to check again."""
    harness.probe.step = None
    with pytest.raises(AlreadyLoggedIn):
        harness.service.start()
    assert harness.signal.seen == [LoginState.IDLE]


def test_an_expiry_and_a_shutdown_signal_the_server() -> None:
    h = Harness(Timeouts(start_s=WAIT_S, code_s=0.2, submit_s=WAIT_S))
    attempt_id, _ = h.awaiting_code()
    h.until(attempt_id, LoginState.EXPIRED)
    h.awaiting_code()
    h.service.shutdown()
    assert h.signal.seen == [LoginState.EXPIRED, LoginState.FAILED]
