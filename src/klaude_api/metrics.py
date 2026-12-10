"""The setup state as Prometheus metrics, on the metrics port.

Each scrape runs the setup check once: the scrape is the event, so there is no
timer and no cache. The setup state is its own signal, apart from the pod's
readiness; which alert reads it, and how, is the installer's choice.
"""

from __future__ import annotations

from http import HTTPStatus

from klaude_api import (
    LABEL_NEXT_STEP,
    METRIC_SETUP_CHECK_SUCCESS,
    METRIC_SETUP_READY,
    PROMETHEUS_CONTENT_TYPE,
    ROUTE_METRICS,
)
from klaude_api.setup_status import SetupCheckError, SetupProbe, SetupStatus
from klaude_api.web import Request, Response, Route

__all__ = ["metrics_routes", "render_setup_metrics"]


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


def metrics_routes(probe: SetupProbe) -> tuple[Route, ...]:
    """GET ROUTE_METRICS -> 200, PROMETHEUS_CONTENT_TYPE, the setup check run once per scrape."""

    def metrics(_request: Request) -> Response:
        try:
            status: SetupStatus | None = probe.check()
        except SetupCheckError:
            status = None
        return Response(HTTPStatus.OK, render_setup_metrics(status).encode(), PROMETHEUS_CONTENT_TYPE)

    return (Route("GET", ROUTE_METRICS, metrics, "metrics"),)
