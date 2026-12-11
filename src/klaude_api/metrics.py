"""The setup state and the repositories' as Prometheus metrics, on the metrics port.

Each scrape runs the setup check once and reads the repositories' recorded
status once: the scrape is the event, so there is no timer and no cache. The
setup state is its own signal, apart from the pod's readiness; which alert
reads it, and how, is the installer's choice.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

from klaude_api import (
    LABEL_NEXT_STEP,
    LABEL_REPOSITORY,
    METRIC_KEPT_SESSIONS,
    METRIC_REPOSITORY_READY,
    METRIC_SETUP_CHECK_SUCCESS,
    METRIC_SETUP_READY,
    PROMETHEUS_CONTENT_TYPE,
    ROUTE_METRICS,
)
from klaude_api.setup_status import SetupCheckError, SetupProbe, SetupStatus
from klaude_api.web import Request, Response, Route

if TYPE_CHECKING:
    from collections.abc import Sequence

    from klaude_api.repository_status import RepositoryStatus, RepositoryStatusSource

__all__ = ["metrics_routes", "render_repository_metrics", "render_setup_metrics"]


def render_setup_metrics(status: SetupStatus | None) -> str:
    """The text exposition for one setup check; status None means the check failed.

    klaude_setup_ready{next_step=""} 1 when set up, {next_step="<step>"} 0 when
    a step is pending, and no sample when the check failed;
    klaude_setup_check_success 1 when the check answered, 0 when it failed.
    """
    lines = [
        f"# HELP {METRIC_SETUP_READY} 1 when the server is signed in, its only setup step;"
        f" {LABEL_NEXT_STEP} names the step still needed.",
        f"# TYPE {METRIC_SETUP_READY} gauge",
    ]
    if status is not None:
        # A SetupStep value is a fixed token: nothing in a label value needs escaping.
        step = "" if status.next_step is None else status.next_step.value
        lines.append(f'{METRIC_SETUP_READY}{{{LABEL_NEXT_STEP}="{step}"}} {1 if status.ready else 0}')
    lines += [
        f"# HELP {METRIC_SETUP_CHECK_SUCCESS} 1 when the setup check ran and answered, 0 when it failed.",
        f"# TYPE {METRIC_SETUP_CHECK_SUCCESS} gauge",
        f"{METRIC_SETUP_CHECK_SUCCESS} {0 if status is None else 1}",
    ]
    return "".join(f"{line}\n" for line in lines)


def render_repository_metrics(statuses: Sequence[RepositoryStatus]) -> str:
    """The text exposition for the repositories' recorded statuses; "" when there are none.

    klaude_repository_ready{repository="<name>"} 1 or 0, and
    klaude_kept_sessions{repository="<name>"} the number of items of kept work, with no sample when that is not known.
    """
    if not statuses:
        return ""
    # A repository's name holds nothing a label value needs escaped.
    lines = [
        f"# HELP {METRIC_REPOSITORY_READY} 1 when the repository's last clone, fetch, free space check or new session"
        " folder succeeded, 0 when it failed.",
        f"# TYPE {METRIC_REPOSITORY_READY} gauge",
        *(f'{METRIC_REPOSITORY_READY}{{{LABEL_REPOSITORY}="{s.name}"}} {1 if s.ready else 0}' for s in statuses),
        f"# HELP {METRIC_KEPT_SESSIONS} Ended sessions' work that is on no remote: folders with uncommitted changes,"
        " and branches or commits not pushed.",
        f"# TYPE {METRIC_KEPT_SESSIONS} gauge",
        *(f'{METRIC_KEPT_SESSIONS}{{{LABEL_REPOSITORY}="{s.name}"}} {s.kept}' for s in statuses if s.kept is not None),
    ]
    return "".join(f"{line}\n" for line in lines)


def metrics_routes(probe: SetupProbe, repositories: RepositoryStatusSource | None) -> tuple[Route, ...]:
    """GET ROUTE_METRICS -> 200, PROMETHEUS_CONTENT_TYPE: the setup check run once per scrape, then what repositories
    reads (None: no repository metrics)."""

    def metrics(_request: Request) -> Response:
        try:
            status: SetupStatus | None = probe.check()
        except SetupCheckError:
            status = None
        text = render_setup_metrics(status)
        if repositories is not None:
            text += render_repository_metrics(repositories.read())
        return Response(HTTPStatus.OK, text.encode(), PROMETHEUS_CONTENT_TYPE)

    return (Route("GET", ROUTE_METRICS, metrics, "metrics"),)
