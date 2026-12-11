"""The setup metrics: the exact exposition text, and one setup check per scrape."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from klaude_api import PROMETHEUS_CONTENT_TYPE, ROUTE_METRICS
from klaude_api.metrics import metrics_routes, render_repository_metrics, render_setup_metrics
from klaude_api.repository_status import DirectoryRepositoryStatusSource, RepositoryStatus
from klaude_api.setup_status import SetupCheckError, SetupStatus, SetupStep
from klaude_api.web import Request, Router

if TYPE_CHECKING:
    from pathlib import Path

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
    router = Router(metrics_routes(probe, None))
    assert scrape(router) == (HTTPStatus.OK, PROMETHEUS_CONTENT_TYPE, render_setup_metrics(probe.status))
    assert probe.checks == 1
    probe.status = SetupStatus(None)
    assert scrape(router)[2] == render_setup_metrics(SetupStatus(None))
    assert probe.checks == 2


def test_a_failing_check_is_still_200() -> None:
    router = Router(metrics_routes(CountingProbe(None), None))
    assert scrape(router) == (HTTPStatus.OK, PROMETHEUS_CONTENT_TYPE, render_setup_metrics(None))


def test_metrics_is_the_only_route() -> None:
    routes = metrics_routes(CountingProbe(None), None)
    assert [(r.method, r.template, r.name) for r in routes] == [("GET", ROUTE_METRICS, "metrics")]


REPOSITORIES = (
    "# HELP klaude_repository_ready 1 when the repository's last clone, fetch, free space check or new session"
    " folder succeeded, 0 when it failed.\n"
    "# TYPE klaude_repository_ready gauge\n"
    'klaude_repository_ready{repository="app"} 1\n'
    'klaude_repository_ready{repository="docs"} 0\n'
    "# HELP klaude_kept_sessions Ended sessions' work that is on no remote: folders with uncommitted changes,"
    " and branches or commits not pushed.\n"
    "# TYPE klaude_kept_sessions gauge\n"
    'klaude_kept_sessions{repository="app"} 0\n'
    'klaude_kept_sessions{repository="docs"} 3\n'
)


def test_repositories() -> None:
    statuses = [RepositoryStatus("app", True, 0), RepositoryStatus("docs", False, 3)]
    assert render_repository_metrics(statuses) == REPOSITORIES
    assert render_repository_metrics([]) == ""


def test_kept_work_that_is_not_known_has_no_sample() -> None:
    text = render_repository_metrics([RepositoryStatus("app", False, None)])
    assert 'klaude_repository_ready{repository="app"} 0\n' in text
    assert "klaude_kept_sessions{" not in text


def test_each_scrape_reads_the_repositories_afresh(tmp_path: Path) -> None:
    router = Router(metrics_routes(CountingProbe(None), DirectoryRepositoryStatusSource(tmp_path)))
    assert scrape(router)[2] == render_setup_metrics(None)
    (tmp_path / "app.json").write_text('{"ready": true, "kept": 0}')
    (tmp_path / "docs.json").write_text('{"ready": false, "kept": 3}')
    assert scrape(router) == (HTTPStatus.OK, PROMETHEUS_CONTENT_TYPE, render_setup_metrics(None) + REPOSITORIES)
