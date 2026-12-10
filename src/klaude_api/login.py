"""The one model of a sign-in attempt: its states, events and transitions.

Pure, no I/O. :func:`transition` is the only definition of how an attempt
moves; the service applies events to it
and never changes an attempt any other way. It never keeps a code:
:class:`LoginCode` checks a pasted code and is handed straight to the CLI.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

from klaude_api.terminal import screen_tail

__all__ = [
    "ACTIVE_STATES",
    "MAX_CODE_CHARS",
    "TERMINAL_STATES",
    "Aborted",
    "CodeSubmitted",
    "DeadlinePassed",
    "FailureReason",
    "InvalidCode",
    "InvalidTransition",
    "LinkShown",
    "LoginAttempt",
    "LoginCode",
    "LoginEvent",
    "LoginState",
    "ProcessExited",
    "Started",
    "Timeouts",
    "transition",
]


class LoginState(StrEnum):
    IDLE = "idle"
    STARTING = "starting"
    AWAITING_CODE = "awaiting_code"
    SUBMITTING = "submitting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"


ACTIVE_STATES: Final[frozenset[LoginState]] = frozenset(
    {LoginState.STARTING, LoginState.AWAITING_CODE, LoginState.SUBMITTING}
)
TERMINAL_STATES: Final[frozenset[LoginState]] = frozenset({LoginState.SUCCEEDED, LoginState.FAILED, LoginState.EXPIRED})


class FailureReason(StrEnum):
    SPAWN_ERROR = "spawn_error"
    NO_LINK = "no_link"
    EXITED = "exited"
    TIMEOUT = "timeout"
    STILL_LOGGED_OUT = "still_logged_out"
    SHUTDOWN = "shutdown"


@dataclass(frozen=True)
class Timeouts:
    """How long each active state may last, in seconds."""

    start_s: float = 30.0  # STARTING -> link seen
    code_s: float = 600.0  # AWAITING_CODE -> code submitted
    submit_s: float = 60.0  # SUBMITTING -> process exit


MAX_CODE_CHARS: Final = 1024
_MIN_CODE_CHARS: Final = 3  # 'c#s'
_FIRST_PRINTABLE: Final = 0x21
_LAST_PRINTABLE: Final = 0x7E


class InvalidCode(ValueError):
    """Never carries the value."""


@dataclass(frozen=True)
class LoginCode:
    """A pasted code in the CLI's own shape, checked before it is written."""

    value: str = field(repr=False)

    @classmethod
    def parse(cls, raw: object) -> LoginCode:
        """The CLI's own contract, made strict. (Claude Code's `auth login`
        trims the line and splits it on '#'; both parts must be non-empty.)

        Accepts a str of 3..MAX_CODE_CHARS chars, each in 0x21..0x7E (no
        whitespace, no control character), with exactly one '#' and a
        non-empty part before and after it. Raises InvalidCode otherwise.
        """
        if not isinstance(raw, str):
            raise InvalidCode("the code must be a string")
        if not _MIN_CODE_CHARS <= len(raw) <= MAX_CODE_CHARS:
            raise InvalidCode(f"the code must be {_MIN_CODE_CHARS} to {MAX_CODE_CHARS} characters")
        if any(not _FIRST_PRINTABLE <= ord(c) <= _LAST_PRINTABLE for c in raw):
            raise InvalidCode("the code may hold only printable ASCII without spaces")
        before, _, after = raw.partition("#")
        if raw.count("#") != 1 or not before or not after:
            raise InvalidCode("the code must be two parts joined by one '#'")
        return cls(raw)

    def __repr__(self) -> str:
        return "LoginCode(<redacted>)"


@dataclass(frozen=True)
class Started:
    attempt_id: str
    at: float


@dataclass(frozen=True)
class LinkShown:
    url: str
    at: float


@dataclass(frozen=True)
class CodeSubmitted:
    at: float


@dataclass(frozen=True)
class ProcessExited:
    status: int
    logged_in: bool
    output: str | None


@dataclass(frozen=True)
class DeadlinePassed:
    output: str | None


@dataclass(frozen=True)
class Aborted:
    reason: FailureReason
    output: str | None


LoginEvent = Started | LinkShown | CodeSubmitted | ProcessExited | DeadlinePassed | Aborted


@dataclass(frozen=True)
class LoginAttempt:
    """One run of `claude auth login`, from start to its end state."""

    attempt_id: str | None
    state: LoginState
    url: str | None = None
    reason: FailureReason | None = None
    exit_status: int | None = None
    detail: str | None = None
    deadline: float | None = None  # monotonic seconds; None outside the active states

    @staticmethod
    def idle() -> LoginAttempt:
        return LoginAttempt(attempt_id=None, state=LoginState.IDLE)


class InvalidTransition(Exception):
    """Names the state and the event type."""

    def __init__(self, state: LoginState, event: LoginEvent) -> None:
        super().__init__(f"no transition from {state.value} on {type(event).__name__}")
        self.state = state


def _ended(attempt: LoginAttempt, state: LoginState, *, exit_status: int | None = None) -> LoginAttempt:
    """SUCCEEDED or EXPIRED: no url, reason, detail or deadline."""
    return LoginAttempt(attempt_id=attempt.attempt_id, state=state, exit_status=exit_status)


def _failed(
    attempt: LoginAttempt,
    reason: FailureReason,
    output: str | None,
    *,
    exit_status: int | None = None,
) -> LoginAttempt:
    return LoginAttempt(
        attempt_id=attempt.attempt_id,
        state=LoginState.FAILED,
        reason=reason,
        exit_status=exit_status,
        detail=None if output is None else screen_tail(output),
    )


def _on_exit(attempt: LoginAttempt, event: ProcessExited) -> LoginAttempt:
    if event.status == 0 and event.logged_in:
        return _ended(attempt, LoginState.SUCCEEDED, exit_status=0)
    if event.status == 0 and attempt.state is LoginState.SUBMITTING:
        return _failed(attempt, FailureReason.STILL_LOGGED_OUT, event.output, exit_status=0)
    return _failed(attempt, FailureReason.EXITED, event.output, exit_status=event.status)


def _on_deadline(attempt: LoginAttempt, event: DeadlinePassed) -> LoginAttempt:
    if attempt.state is LoginState.STARTING:
        return _failed(attempt, FailureReason.NO_LINK, event.output)
    if attempt.state is LoginState.AWAITING_CODE:
        return _ended(attempt, LoginState.EXPIRED)
    return _failed(attempt, FailureReason.TIMEOUT, event.output)  # SUBMITTING


def transition(attempt: LoginAttempt, event: LoginEvent, timeouts: Timeouts) -> LoginAttempt:  # noqa: PLR0911 - one return per table row
    """Total over this table; any other pair raises InvalidTransition.

    IDLE|SUCCEEDED|FAILED|EXPIRED + Started -> STARTING(new id, deadline=at+start_s,
        every other field cleared)
    STARTING + LinkShown -> AWAITING_CODE(url, deadline=at+code_s)
    STARTING + DeadlinePassed -> FAILED(NO_LINK)
    AWAITING_CODE + CodeSubmitted -> SUBMITTING(url=None, deadline=at+submit_s)
    AWAITING_CODE + DeadlinePassed -> EXPIRED
    SUBMITTING + DeadlinePassed -> FAILED(TIMEOUT)
    ACTIVE + ProcessExited(0, logged_in=True) -> SUCCEEDED(exit_status=0)
    SUBMITTING + ProcessExited(0, logged_in=False) -> FAILED(STILL_LOGGED_OUT, exit_status=0)
    ACTIVE + ProcessExited(any other) -> FAILED(EXITED, exit_status=status)
    ACTIVE + Aborted(reason) -> FAILED(reason)
    TERMINAL + ProcessExited | DeadlinePassed -> unchanged (the process reaped after a kill)

    Invariants:
    - url is set only in AWAITING_CODE.
    - Every FAILED end sets detail = terminal.screen_tail(output) when the event's
      output is not None.
    - EXPIRED and SUCCEEDED never carry detail.
    - deadline is None in every terminal state.
    """
    state = attempt.state
    active = state in ACTIVE_STATES
    match event:
        case Started(attempt_id=attempt_id, at=at) if not active:
            return LoginAttempt(
                attempt_id=attempt_id,
                state=LoginState.STARTING,
                deadline=at + timeouts.start_s,
            )
        case LinkShown(url=url, at=at) if state is LoginState.STARTING:
            return replace(attempt, state=LoginState.AWAITING_CODE, url=url, deadline=at + timeouts.code_s)
        case CodeSubmitted(at=at) if state is LoginState.AWAITING_CODE:
            return replace(attempt, state=LoginState.SUBMITTING, url=None, deadline=at + timeouts.submit_s)
        case DeadlinePassed() if active:
            return _on_deadline(attempt, event)
        case ProcessExited() if active:
            return _on_exit(attempt, event)
        case Aborted(reason=reason, output=output) if active:
            return _failed(attempt, reason, output)
        case ProcessExited() | DeadlinePassed() if state in TERMINAL_STATES:
            return attempt
    raise InvalidTransition(state, event)
