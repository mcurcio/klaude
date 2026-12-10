"""The sign-in attempt's transitions, its error detail, and the code's shape."""

from __future__ import annotations

import pytest

from klaude_api.login import (
    ACTIVE_STATES,
    MAX_CODE_CHARS,
    TERMINAL_STATES,
    Aborted,
    CodeSubmitted,
    DeadlinePassed,
    FailureReason,
    InvalidCode,
    InvalidTransition,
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

T = Timeouts(start_s=30.0, code_s=600.0, submit_s=60.0)
URL = "https://claude.com/cai/oauth/authorize?state=x"
S = LoginState
R = FailureReason


def at(state: LoginState) -> LoginAttempt:  # noqa: PLR0911 - one return per state
    """An attempt in `state`, shaped as the transitions leave it."""
    if state is S.IDLE:
        return LoginAttempt.idle()
    if state is S.STARTING:
        return LoginAttempt("a1", S.STARTING, deadline=130.0)
    if state is S.AWAITING_CODE:
        return LoginAttempt("a1", S.AWAITING_CODE, url=URL, deadline=700.0)
    if state is S.SUBMITTING:
        return LoginAttempt("a1", S.SUBMITTING, deadline=260.0)
    if state is S.FAILED:
        return LoginAttempt("a1", S.FAILED, reason=R.EXITED, exit_status=1, detail="boom")
    if state is S.SUCCEEDED:
        return LoginAttempt("a1", S.SUCCEEDED, exit_status=0)
    return LoginAttempt("a1", state)


# --- every row of the table --------------------------------------------------


@pytest.mark.parametrize("state", [S.IDLE, S.SUCCEEDED, S.FAILED, S.EXPIRED])
def test_started_from_idle_or_an_end_starts_fresh(state: LoginState) -> None:
    after = transition(at(state), Started("a2", 100.0), T)
    assert after == LoginAttempt("a2", S.STARTING, deadline=130.0)


def test_link_shown_awaits_the_code() -> None:
    after = transition(at(S.STARTING), LinkShown(URL, 110.0), T)
    assert after == LoginAttempt("a1", S.AWAITING_CODE, url=URL, deadline=710.0)


def test_no_link_before_the_deadline_fails_no_link() -> None:
    after = transition(at(S.STARTING), DeadlinePassed(None), T)
    assert after == LoginAttempt("a1", S.FAILED, reason=R.NO_LINK)


def test_a_code_clears_the_url_and_moves_the_deadline() -> None:
    after = transition(at(S.AWAITING_CODE), CodeSubmitted(200.0), T)
    assert after == LoginAttempt("a1", S.SUBMITTING, deadline=260.0)


def test_no_code_before_the_deadline_expires() -> None:
    after = transition(at(S.AWAITING_CODE), DeadlinePassed(None), T)
    assert after == LoginAttempt("a1", S.EXPIRED)


def test_no_exit_after_the_code_fails_timeout() -> None:
    after = transition(at(S.SUBMITTING), DeadlinePassed(None), T)
    assert after == LoginAttempt("a1", S.FAILED, reason=R.TIMEOUT)


@pytest.mark.parametrize("state", sorted(ACTIVE_STATES))
def test_exit_0_logged_in_succeeds(state: LoginState) -> None:
    after = transition(at(state), ProcessExited(0, True, "Login successful.\n"), T)
    assert after == LoginAttempt("a1", S.SUCCEEDED, exit_status=0)


def test_exit_0_still_logged_out_fails() -> None:
    after = transition(at(S.SUBMITTING), ProcessExited(0, False, None), T)
    assert after == LoginAttempt("a1", S.FAILED, reason=R.STILL_LOGGED_OUT, exit_status=0)


@pytest.mark.parametrize(
    ("state", "status", "logged_in"),
    [
        (S.STARTING, 1, False),
        (S.AWAITING_CODE, 0, False),
        (S.STARTING, 0, False),
        (S.SUBMITTING, 1, True),
        (S.SUBMITTING, -15, False),
    ],
)
def test_any_other_exit_fails_exited(state: LoginState, status: int, logged_in: bool) -> None:
    after = transition(at(state), ProcessExited(status, logged_in, None), T)
    assert after == LoginAttempt("a1", S.FAILED, reason=R.EXITED, exit_status=status)


@pytest.mark.parametrize("state", sorted(ACTIVE_STATES))
@pytest.mark.parametrize("reason", [R.SPAWN_ERROR, R.SHUTDOWN])
def test_aborted_fails_with_its_reason(state: LoginState, reason: FailureReason) -> None:
    after = transition(at(state), Aborted(reason, None), T)
    assert after == LoginAttempt("a1", S.FAILED, reason=reason)


@pytest.mark.parametrize("state", sorted(TERMINAL_STATES))
@pytest.mark.parametrize("event", [ProcessExited(-15, False, "x"), DeadlinePassed("x")])
def test_end_states_absorb_exit_and_deadline(state: LoginState, event: LoginEvent) -> None:
    before = at(state)
    assert transition(before, event, T) is before


ALL_EVENTS: list[LoginEvent] = [
    Started("a2", 1.0),
    LinkShown(URL, 1.0),
    CodeSubmitted(1.0),
    ProcessExited(0, True, None),
    DeadlinePassed(None),
    Aborted(R.SHUTDOWN, None),
]
LISTED: set[tuple[LoginState, type[object]]] = {
    *((s, Started) for s in (S.IDLE, *TERMINAL_STATES)),
    (S.STARTING, LinkShown),
    (S.AWAITING_CODE, CodeSubmitted),
    *((s, DeadlinePassed) for s in (*ACTIVE_STATES, *TERMINAL_STATES)),
    *((s, ProcessExited) for s in (*ACTIVE_STATES, *TERMINAL_STATES)),
    *((s, Aborted) for s in ACTIVE_STATES),
}
UNLISTED = [(state, event) for state in S for event in ALL_EVENTS if (state, type(event)) not in LISTED]


@pytest.mark.parametrize(("state", "event"), UNLISTED)
def test_an_unlisted_pair_raises(state: LoginState, event: LoginEvent) -> None:
    with pytest.raises(InvalidTransition, match=f"{state.value}.*{type(event).__name__}"):
        transition(at(state), event, T)


def test_the_table_covers_some_unlisted_pairs() -> None:
    # Guards the parametrisation above against an empty list.
    assert (S.IDLE, ALL_EVENTS[1]) in UNLISTED
    assert (S.STARTING, ALL_EVENTS[0]) in UNLISTED


@pytest.mark.parametrize("state", sorted(TERMINAL_STATES))
def test_no_end_state_has_a_deadline_or_url(state: LoginState) -> None:
    for active in ACTIVE_STATES:
        events: list[LoginEvent] = [
            ProcessExited(0, True, None),
            DeadlinePassed(None),
            Aborted(R.SHUTDOWN, None),
        ]
        for event in events:
            after = transition(at(active), event, T)
            assert after.deadline is None
            assert after.url is None


# --- detail ------------------------------------------------------------------


def test_a_failed_exit_carries_the_stripped_tail() -> None:
    output = "\x1b[31mLogin failed: invalid_grant\x1b[0m\n"
    after = transition(at(S.SUBMITTING), ProcessExited(1, False, output), T)
    assert after.state is S.FAILED
    assert after.reason is R.EXITED
    assert after.exit_status == 1
    assert after.detail is not None
    assert after.detail.rstrip("\n").endswith("Login failed: invalid_grant")
    assert "\x1b" not in after.detail


def test_expired_carries_no_detail() -> None:
    output = "If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?x=1\n"
    after = transition(at(S.AWAITING_CODE), DeadlinePassed(output), T)
    assert after.state is S.EXPIRED
    assert after.detail is None


def test_succeeded_carries_no_detail() -> None:
    after = transition(at(S.SUBMITTING), ProcessExited(0, True, "Login successful.\n"), T)
    assert after.detail is None


def test_no_link_and_timeout_carry_the_tail() -> None:
    no_link = transition(at(S.STARTING), DeadlinePassed("Error: offline\n"), T)
    timeout = transition(at(S.SUBMITTING), DeadlinePassed("still waiting\n"), T)
    assert no_link.detail == "Error: offline\n"
    assert timeout.detail == "still waiting\n"


# --- the code ----------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        *("", "abc", "#abc", "abc#", "a#b#c", " a#b", "a#b\r", "a#\x03"),
        "a#" + "b" * (MAX_CODE_CHARS - 1),
        42,
        None,
    ],
)
def test_a_malformed_code_is_refused(raw: object) -> None:
    with pytest.raises(InvalidCode) as raised:
        LoginCode.parse(raw)
    if isinstance(raw, str) and raw:
        assert raw not in str(raised.value)


def test_the_longest_code_is_accepted() -> None:
    raw = "a#" + "b" * (MAX_CODE_CHARS - 2)
    assert LoginCode.parse(raw).value == raw


def test_a_well_formed_code_is_accepted() -> None:
    assert LoginCode.parse("AbC-_.~#123").value == "AbC-_.~#123"


def test_the_code_never_shows_in_its_repr() -> None:
    code = LoginCode.parse("AbC-_.~#123")
    assert "AbC" not in repr(code)
    assert "AbC" not in str(code)
    assert repr(code) == "LoginCode(<redacted>)"
