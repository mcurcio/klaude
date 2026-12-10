"""The v1 route table: health, the setup status and, when enabled, the sign-in page and its JSON API.

Each route maps one HTTP shape onto one service or probe call; the rules live
in the service and the login model. Sign-in off is the absence of its routes:
they are never registered, so the router answers 404 for them. A later API
adds rows here.
"""

from __future__ import annotations

import json
import math
import time
from http import HTTPStatus
from importlib import resources
from typing import Final

from klaude_api import (
    ROUTE_APP_CSS,
    ROUTE_APP_JS,
    ROUTE_HEALTHZ,
    ROUTE_INDEX,
    ROUTE_LOGIN,
    ROUTE_LOGIN_ATTEMPT,
    ROUTE_LOGIN_CODE,
    ROUTE_STATUS,
)
from klaude_api.login import (
    ACTIVE_STATES,
    InvalidCode,
    LoginAttempt,
    LoginCode,
    LoginState,
)
from klaude_api.service import (
    AlreadyLoggedIn,
    LoginService,
    NotAwaitingCode,
    UnknownAttempt,
)
from klaude_api.setup_status import SetupCheckError, SetupProbe, SetupStatus
from klaude_api.web import Handler, Request, Response, Route

__all__ = ["LONG_POLL_S", "v1_routes"]

LONG_POLL_S: Final = 10.0  # below common proxy timeouts (15 s)

# The static files: a fixed allowlist, path -> (file, content type).
_STATIC: Final[dict[str, tuple[str, str]]] = {
    ROUTE_INDEX: ("index.html", "text/html; charset=utf-8"),
    ROUTE_APP_JS: ("app.js", "text/javascript; charset=utf-8"),
    ROUTE_APP_CSS: ("app.css", "text/css; charset=utf-8"),
}


def _setup_view(status: SetupStatus) -> dict[str, object]:
    return {
        "ready": status.ready,
        "next_step": None if status.next_step is None else status.next_step.value,
    }


def _login_view(attempt: LoginAttempt) -> dict[str, object]:
    expires_in_s = None
    if attempt.state in ACTIVE_STATES and attempt.deadline is not None:
        expires_in_s = max(0, math.ceil(attempt.deadline - time.monotonic()))
    return {
        "attempt": attempt.attempt_id,
        "state": attempt.state.value,
        "url": attempt.url,
        "reason": None if attempt.reason is None else attempt.reason.value,
        "exit_status": attempt.exit_status,
        "detail": attempt.detail,
        "expires_in_s": expires_in_s,
    }


def _login_summary(attempt: LoginAttempt) -> dict[str, object]:
    """The LoginView for the status route, which only reports: without the link, which can carry an address."""
    return {key: value for key, value in _login_view(attempt).items() if key != "url"}


def _json_object(body: bytes) -> dict[str, object] | None:
    """The body as a JSON object; {} for an empty body; None when it is not one."""
    if not body:
        return {}
    try:
        parsed: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _static(file: str, content_type: str) -> Handler:
    content = (resources.files("klaude_api") / "static" / file).read_bytes()
    response = Response(HTTPStatus.OK, content, content_type)
    return lambda _request: response


def v1_routes(probe: SetupProbe, sign_in: LoginService | None) -> tuple[Route, ...]:
    """Always:
    - GET /healthz -> 200 {"status":"ok"}. Runs nothing.
    - GET /api/v1/status -> 200 {"setup": SetupView} plus "login": LoginView
      without its url when sign_in is given; 500 setup_check_failed on SetupCheckError.

    Only when sign_in is given (otherwise these are not registered: 404 not_found):
    - GET /, GET /app.js, GET /app.css: the static files (static/index.html
      etc.), a fixed allowlist read with importlib.resources.
    - POST /api/v1/login (body {} allowed) -> 202 LoginView when created, 200
      when existing; 409 already_logged_in; 500 setup_check_failed.
    - GET /api/v1/login/{attempt}[?after=<LoginState value>] -> 200 LoginView,
      waiting up to LONG_POLL_S when `after` is given; 400 bad_request for an
      unknown state value; 404 unknown_attempt.
    - POST /api/v1/login/{attempt}/code, body {"code": str} -> 202 LoginView;
      400 bad_request (not a JSON object with a str 'code'); 400 invalid_code
      (from LoginCode.parse, run before the service, so the attempt stays
      AWAITING_CODE); 404 unknown_attempt; 409 not_awaiting_code.
    SetupView = {"ready": bool, "next_step": SetupStep value | null}
    LoginView = {"attempt": str|null, "state": str, "url": str|null,
      "reason": str|null, "exit_status": int|null, "detail": str|null,
      "expires_in_s": int|null}
    expires_in_s = ceil(deadline - clock()) while active.
    """

    def healthz(_request: Request) -> Response:
        return Response.json(HTTPStatus.OK, {"status": "ok"})

    def status(_request: Request) -> Response:
        try:
            setup = probe.check()
        except SetupCheckError:
            return Response.error(HTTPStatus.INTERNAL_SERVER_ERROR, "setup_check_failed")
        view: dict[str, object] = {"setup": _setup_view(setup)}
        if sign_in is not None:
            view["login"] = _login_summary(sign_in.current())
        return Response.json(HTTPStatus.OK, view)

    always = (
        Route("GET", ROUTE_HEALTHZ, healthz, "healthz"),
        Route("GET", ROUTE_STATUS, status, "status"),
    )
    if sign_in is None:
        return always
    return always + _sign_in_routes(sign_in)


def _sign_in_routes(service: LoginService) -> tuple[Route, ...]:
    """The sign-in page and its JSON API (v1_routes describes each)."""

    def start_login(request: Request) -> Response:
        if _json_object(request.body) is None:
            return Response.error(HTTPStatus.BAD_REQUEST, "bad_request")
        try:
            attempt, created = service.start()
        except AlreadyLoggedIn:
            return Response.error(HTTPStatus.CONFLICT, "already_logged_in")
        except SetupCheckError:
            return Response.error(HTTPStatus.INTERNAL_SERVER_ERROR, "setup_check_failed")
        code = HTTPStatus.ACCEPTED if created else HTTPStatus.OK
        return Response.json(code, _login_view(attempt))

    def get_login(request: Request) -> Response:
        attempt_id = request.params["attempt"]
        after = request.query.get("after")
        try:
            if after is None:
                attempt = service.current()
                if attempt.attempt_id != attempt_id:
                    raise UnknownAttempt("no such attempt")
            else:
                try:
                    seen = LoginState(after)
                except ValueError:
                    return Response.error(HTTPStatus.BAD_REQUEST, "bad_request")
                attempt = service.wait_change(attempt_id, seen, LONG_POLL_S)
        except UnknownAttempt:
            return Response.error(HTTPStatus.NOT_FOUND, "unknown_attempt")
        return Response.json(HTTPStatus.OK, _login_view(attempt))

    def submit_code(request: Request) -> Response:
        body = _json_object(request.body)
        raw = None if body is None else body.get("code")
        if not isinstance(raw, str):
            return Response.error(HTTPStatus.BAD_REQUEST, "bad_request")
        try:
            code = LoginCode.parse(raw)
        except InvalidCode:
            return Response.error(HTTPStatus.BAD_REQUEST, "invalid_code")
        try:
            attempt = service.submit_code(request.params["attempt"], code)
        except UnknownAttempt:
            return Response.error(HTTPStatus.NOT_FOUND, "unknown_attempt")
        except NotAwaitingCode:
            return Response.error(HTTPStatus.CONFLICT, "not_awaiting_code")
        return Response.json(HTTPStatus.ACCEPTED, _login_view(attempt))

    static = (
        Route("GET", path, _static(file, content_type), f"static:{file}")
        for path, (file, content_type) in _STATIC.items()
    )
    return (
        *static,
        Route("POST", ROUTE_LOGIN, start_login, "login_start"),
        Route("GET", ROUTE_LOGIN_ATTEMPT, get_login, "login_get"),
        Route("POST", ROUTE_LOGIN_CODE, submit_code, "login_code"),
    )
