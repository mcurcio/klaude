"""klaude's control API: a small web service beside the Claude Code server.

It answers whether the server's one-time setup is done (a status route and a
Prometheus metric, each its own signal, apart from the pod's readiness) and,
when the installer enables it, serves a sign-in page that runs
``claude auth login`` on pipes, shows the sign-in link and takes the pasted
code. Standard library only; it runs as ``python -I -m klaude_api``.

This module is the API's public contract, one home for each name: the
environment the chart sets, the routes and the metrics. Every other module
imports these names; none repeats a literal.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "CLAUDE_CONFIG_DIR",
    "ENV_ALLOWED_HOSTS",
    "ENV_CLAUDE_BIN",
    "ENV_CLAUDE_CONFIG_DIR",
    "ENV_CLAUDE_HOME",
    "ENV_METRICS_PORT",
    "ENV_POD_IPS",
    "ENV_PORT",
    "ENV_READY_SCRIPT",
    "ENV_SIGN_IN",
    "ENV_WORKSPACE_DIR",
    "LABEL_NEXT_STEP",
    "METRIC_SETUP_CHECK_SUCCESS",
    "METRIC_SETUP_READY",
    "PROMETHEUS_CONTENT_TYPE",
    "ROUTE_APP_CSS",
    "ROUTE_APP_JS",
    "ROUTE_HEALTHZ",
    "ROUTE_INDEX",
    "ROUTE_LOGIN",
    "ROUTE_LOGIN_ATTEMPT",
    "ROUTE_LOGIN_CODE",
    "ROUTE_METRICS",
    "ROUTE_STATUS",
]

# -- Environment (set by the chart, or by the image where the image owns the fact) --

# The API's HTTP port: health, status and, when enabled, the sign-in routes. 1..65535.
ENV_PORT: Final = "KLAUDE_API_PORT"
# The metrics port, its own listener so a network policy can admit a scraper only. 1..65535, != ENV_PORT.
ENV_METRICS_PORT: Final = "KLAUDE_API_METRICS_PORT"
# Absolute path of the ready script inside the API image (set by the image).
ENV_READY_SCRIPT: Final = "KLAUDE_API_READY_SCRIPT"
# Absolute path of the server's home; given only to children (as HOME). The workspace's trust entry is keyed by it.
ENV_CLAUDE_HOME: Final = "KLAUDE_API_CLAUDE_HOME"
# Absolute path of Claude Code's state directory (on the config volume, mounted into the API container); given only
# to children, as CLAUDE_CONFIG_DIR.
ENV_CLAUDE_CONFIG_DIR: Final = "KLAUDE_API_CLAUDE_CONFIG_DIR"
# "true" or "false"; absent means "false". Only "true" registers the sign-in routes.
ENV_SIGN_IN: Final = "KLAUDE_API_SIGN_IN"
# Shared with the server image: absolute path of the installed Claude Code binary (set by both images).
# Read only when sign-in is enabled.
ENV_CLAUDE_BIN: Final = "KLAUDE_CLAUDE_BIN"
# Shared with the server image: the workspace directory, relative to the home. Passed to the ready script.
ENV_WORKSPACE_DIR: Final = "KLAUDE_WORKSPACE_DIR"
# The Host names both listeners answer for besides loopback and ENV_POD_IPS, comma-separated: DNS names or IP
# addresses, no port. The chart sets the Service's names and api.allowedHosts. Absent or empty: none.
ENV_ALLOWED_HOSTS: Final = "KLAUDE_API_ALLOWED_HOSTS"
# The pod's own IP addresses, comma-separated (the downward API's status.podIPs): the Host the kubelet's probes and
# a PodMonitor's scrape send. Absent or empty: none.
ENV_POD_IPS: Final = "KLAUDE_API_POD_IPS"

# -- Claude Code's own environment, given to the children ------------------------------

# Where Claude Code keeps all its state, .claude.json and the sign-in included (the server image sets it too).
CLAUDE_CONFIG_DIR: Final = "CLAUDE_CONFIG_DIR"

# -- Routes on ENV_PORT --------------------------------------------------------------

ROUTE_HEALTHZ: Final = "/healthz"  # GET: the pod's readiness and liveness; runs nothing
ROUTE_STATUS: Final = "/api/v1/status"  # GET: {"setup": SetupView[, "login": LoginView]}
# The sign-in routes below are registered only when ENV_SIGN_IN is "true"; otherwise they answer 404.
ROUTE_INDEX: Final = "/"  # GET: the sign-in page
ROUTE_APP_JS: Final = "/app.js"
ROUTE_APP_CSS: Final = "/app.css"
ROUTE_LOGIN: Final = "/api/v1/login"  # POST: start a sign-in, or return the running one
ROUTE_LOGIN_ATTEMPT: Final = "/api/v1/login/{attempt}"  # GET [?after=<state>]: the attempt, long-polled
ROUTE_LOGIN_CODE: Final = "/api/v1/login/{attempt}/code"  # POST {"code": str}: feed the pasted code

# -- Route on ENV_METRICS_PORT --------------------------------------------------------

ROUTE_METRICS: Final = "/metrics"  # GET: Prometheus text exposition, the setup check run per scrape
PROMETHEUS_CONTENT_TYPE: Final = "text/plain; version=0.0.4; charset=utf-8"

# -- Metrics --------------------------------------------------------------------------

# Gauge, one series, present only when the setup check answered: 1 when set up (next_step=""),
# 0 when a step is still needed (next_step = "login" | "remote-control" | "workspace-trust").
METRIC_SETUP_READY: Final = "klaude_setup_ready"
LABEL_NEXT_STEP: Final = "next_step"
# Gauge, always present: 1 when this scrape's setup check answered, 0 when it failed.
METRIC_SETUP_CHECK_SUCCESS: Final = "klaude_setup_check_success"
