"""The setup metrics: the exact exposition text, and one setup check per scrape."""

from __future__ import annotations

from http import HTTPStatus

import pytest

from klaude_api import PROMETHEUS_CONTENT_TYPE, ROUTE_METRICS
from klaude_api.metrics import metrics_routes, render_setup_metrics
from klaude_api.setup_status import SetupCheckError, SetupStatus, SetupStep
from klaude_api.web import Request, Router

READY_HELP = (
    "# HELP klaude_setup_ready 1 when the server is signed in, its only setup step;"
    " next_step names the step still needed.\n"
    "# TYPE klaude_setup_ready gauge\n"
)
CHECK_HELP = (
    "# HELP klaude_setup_check_success 1 when the setup check ran and answered, 0 when it failed.\n"
    "# TYPE klaude_setup_check_success gauge\n"
)


def test_ready() -> None:
    assert render_setup_metrics(SetupStatus(None)) == (
        f'{READY_HELP}klaude_setup_ready{{next_step=""}} 1\n{CHECK_HELP}klaude_setup_check_success 1\n'
    )


@pytest.mark.parametrize("step", list(SetupStep))
def test_a_pending_step(step: SetupStep) -> None:
    assert render_setup_metrics(SetupStatus(step)) == (
        f'{READY_HELP}klaude_setup_ready{{next_step="{step.value}"}} 0\n{CHECK_HELP}klaude_setup_check_success 1\n'
    )


def test_a_failed_check_has_no_ready_sample() -> None:
    assert render_setup_metrics(None) == f"{READY_HELP}{CHECK_HELP}klaude_setup_check_success 0\n"


class CountingProbe:
    def __init__(self, status: SetupStatus | None) -> None:
        self.status = status
        self.checks = 0

    def check(self) -> SetupStatus:
        self.checks += 1
        if self.status is None:
            raise SetupCheckError("ready script exited 2")
        return self.status


def scrape(router: Router) -> tuple[HTTPStatus, str, str]:
    response, name = router.dispatch(Request("GET", ROUTE_METRICS, {}, {}, b""))
    assert name == "metrics"
    return response.status, response.content_type, response.body.decode()


def test_each_scrape_runs_the_check_once() -> None:
    probe = CountingProbe(SetupStatus(SetupStep.LOGIN))
    router = Router(metrics_routes(probe))
    assert scrape(router) == (HTTPStatus.OK, PROMETHEUS_CONTENT_TYPE, render_setup_metrics(probe.status))
    assert probe.checks == 1
    probe.status = SetupStatus(None)
    assert scrape(router)[2] == render_setup_metrics(SetupStatus(None))
    assert probe.checks == 2


def test_a_failing_check_is_still_200() -> None:
    router = Router(metrics_routes(CountingProbe(None)))
    assert scrape(router) == (HTTPStatus.OK, PROMETHEUS_CONTENT_TYPE, render_setup_metrics(None))


def test_metrics_is_the_only_route() -> None:
    routes = metrics_routes(CountingProbe(None))
    assert [(r.method, r.template, r.name) for r in routes] == [("GET", ROUTE_METRICS, "metrics")]
