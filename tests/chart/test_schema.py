"""values.schema.json: what the chart refuses, through the real `helm template`."""

from __future__ import annotations

import json
import re

import pytest

from klaude_api.web import HostAllowlist
from tests.api.test_settings import EMAILS, NOT_EMAILS
from tests.chart.conftest import CHART, render, render_error

SCHEMA_ERROR = "values don't meet the specifications of the schema"


def _refused(values: dict[str, object]) -> None:
    assert SCHEMA_ERROR in render_error(values)


@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "DISABLE_GROWTHBOOK",
    ],
)
def test_refuses_env_that_disables_remote_control(name: str) -> None:
    _refused({"server": {"extraEnv": [{"name": name, "value": "x"}]}})


def test_accepts_other_extra_env() -> None:
    render({"server": {"extraEnv": [{"name": "TOOLS_API_KEY", "value": "x"}]}})


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/app",
        "git@github.com:example/app.git",
        "ssh://git@github.com/example/app",
        "file:///srv/app.git",
        "https://token@github.com/example/app",
        "https://user:token@github.com/example/app",
        "https://github.com",
        "https://github.com/example/app?x=1",
        "https://github.com/example/a b",
        "",
    ],
)
def test_refuses_a_repository_url_that_is_not_https_or_has_credentials(url: str) -> None:
    _refused({"repositories": [{"url": url}]})


@pytest.mark.parametrize("name", ["", "a/b", "..", ".hidden", "a b", "+a", "a" * 64])
def test_refuses_a_repository_name_that_is_no_folder_name(name: str) -> None:
    _refused({"repositories": [{"url": "https://github.com/example/app", "name": name}]})


def test_refuses_a_repository_without_a_url() -> None:
    _refused({"repositories": [{"name": "app"}]})


@pytest.mark.parametrize("sessions", [0, 33, 1.5, "4"])
def test_refuses_a_number_of_sessions_out_of_range(sessions: object) -> None:
    _refused({"server": {"sessionsPerRepository": sessions}})


@pytest.mark.parametrize("sessions", [1, 32])
def test_accepts_up_to_claude_codes_capacity(sessions: int) -> None:
    """32 is Claude Code's default `--capacity`, kept as the chart's cap; the server opens no session of its own."""
    render({"server": {"sessionsPerRepository": sessions}})


@pytest.mark.parametrize("space", ["2", "2G", "1.5Gi", "-1Gi", "2Gib", "", 2])
def test_refuses_a_free_space_klaude_checkout_does_not_read(space: object) -> None:
    _refused({"server": {"minFreeSpace": space}})


def test_refuses_an_egress_rule_that_is_no_object() -> None:
    _refused({"networkPolicy": {"egress": ["api.anthropic.com"]}})


@pytest.mark.parametrize("name", ["", "a" * 201])
def test_refuses_a_name_of_no_sensible_length(name: str) -> None:
    _refused({"name": name})


@pytest.mark.parametrize("sha", ["abc", "A" * 64, "g" * 64, "0" * 63])
def test_refuses_bad_checksum(sha: str) -> None:
    _refused({"claudeCode": {"sha256": {"amd64": sha}}})


def test_refuses_trailing_slash_download_url() -> None:
    _refused({"claudeCode": {"downloadBaseUrl": "https://downloads.example.com/releases/"}})


def test_refuses_bad_version() -> None:
    _refused({"claudeCode": {"version": "2.1"}})


@pytest.mark.parametrize(
    "host",
    [
        "api.example.test:443",
        "API.example.test",
        "*.example.test",
        "a..b",
        "-a.example",
        "a_b.example",
        "[2001:db8::1]",
    ],
)
def test_refuses_an_allowed_host_that_is_no_dns_name_or_ip(host: str) -> None:
    _refused({"api": {"allowedHosts": [host]}})


# Colon-holding strings that are no IPv6 address (HostAllowlist.entry refuses each, so helm template must too).
NOT_IPV6 = [
    "::::",
    ":::",
    "1:::2",
    "1::2::3",
    ":1",
    "1:",
    "1:2:3:4:5:6:7",
    "1:2:3:4:5:6:7:8:9",
    "1:2:3:4:5:6:7::8",
    "12345::",
    "g::1",
    "::1.2.3",
    "::1.2.3.256",
    "::1.2.3.04",
    "::1.2.3.4:5",
    "1.2.3.4::",
    "1:2:3:4:5:6:7:1.2.3.4",
    "::ffff:1.2.3.4.5",
]
IPV6 = [
    "::",
    "::1",
    "1::",
    "2001:db8::10",
    "2001:DB8::10",
    "1:2:3:4:5:6:7:8",
    "1::2:3:4:5:6:7",
    "1:2:3:4:5:6::",
    "0001:0db8:0000:0000:0000:0000:0000:0010",
    "::ffff:192.0.2.10",
    "64:ff9b::192.0.2.10",
    "1:2:3:4:5:6:1.2.3.4",
    "::1.2.3.4",
]


# A zone (fe80::1%eth0) never appears in a Host header unescaped, so the schema refuses it though Python parses it.
@pytest.mark.parametrize("host", [*NOT_IPV6, "fe80::1%eth0"])
def test_refuses_an_allowed_host_that_is_no_ipv6_address(host: str) -> None:
    _refused({"api": {"allowedHosts": [host]}})


@pytest.mark.parametrize("host", ["api.example.test", "localhost", "192.0.2.10", *IPV6])
def test_accepts_an_allowed_host(host: str) -> None:
    render({"api": {"allowedHosts": [host]}})


def test_ipv6_pattern_agrees_with_the_api() -> None:
    """The schema's IPv6 pattern matches exactly the colon-holding entries the API's parser takes."""
    schema = json.loads((CHART / "values.schema.json").read_text())
    (_, ipv6) = schema["properties"]["api"]["properties"]["allowedHosts"]["items"]["anyOf"]
    pattern = re.compile(ipv6["pattern"])

    def parsed(host: str) -> bool:
        try:
            HostAllowlist.entry(host)
        except ValueError:
            return False
        return True

    for host in [*NOT_IPV6, *IPV6]:
        assert bool(pattern.fullmatch(host)) == parsed(host), host


@pytest.mark.parametrize("domain", ["", "cluster.local.", "Cluster.Local", "-cluster"])
def test_refuses_a_cluster_domain_that_is_no_dns_name(domain: str) -> None:
    _refused({"clusterDomain": domain})


def test_refuses_bad_image_digest() -> None:
    _refused({"api": {"image": {"digest": "sha256:short"}}})


@pytest.mark.parametrize(
    "values",
    [
        {"unknownKey": True},
        {"server": {"unknownKey": True}},
        {"repositories": [{"url": "https://github.com/example/app", "branch": "main"}]},
        {"api": {"signIn": {"enabled": True, "open": True}}},
        {"docker": {"privileged": True}},
        {"docker": {"storage": {"existingClaim": "mine"}}},
    ],
    ids=["top-level", "server", "repositories", "api.signIn", "docker", "docker.storage"],
)
def test_refuses_unknown_keys(values: dict[str, object]) -> None:
    _refused(values)


@pytest.mark.parametrize("key", ["sessionNamePrefix", "hostnamePrefix", "workspaceDir", "tmpSize"])
def test_refuses_the_removed_server_keys(key: str) -> None:
    _refused({"server": {key: "1Gi"}})


@pytest.mark.parametrize("email", NOT_EMAILS)
def test_refuses_a_sign_in_email_the_api_refuses(email: str) -> None:
    _refused({"api": {"signIn": {"email": email}}})


@pytest.mark.parametrize("email", ["", *EMAILS])
def test_accepts_a_sign_in_email_the_api_takes(email: str) -> None:
    render({"api": {"signIn": {"enabled": True, "email": email}}})


@pytest.mark.parametrize(
    "values",
    [
        {"storage": {"kind": "hostPath"}},
        {"storage": {"volumeMode": "block"}},
        {"image": {"tag": ""}},
        {"acceptPrivileged": "yes"},
    ],
    ids=["kind", "volumeMode", "image.tag", "acceptPrivileged"],
)
def test_refuses_a_docker_value_out_of_range(values: dict[str, object]) -> None:
    _refused({"docker": values})


def test_refuses_mcp_server_name_with_dot() -> None:
    _refused({"mcpServers": {"tools.example": {"url": "https://mcp.example.com/mcp"}}})


def test_refuses_mcp_server_without_url() -> None:
    _refused({"mcpServers": {"tools": {"headers": {"X-Key": "v"}}}})


@pytest.mark.parametrize(
    "values",
    [
        {"persistence": {"config": {"size": 20}}},
        {"persistence": {"workspace": {"size": "20"}}},
        {"persistence": {"workspace": {"size": "8gb"}}},
        {"docker": {"storage": {"size": "20"}}},
    ],
    ids=["number", "bare-string", "bad-unit", "docker"],
)
def test_refuses_a_quantity_without_a_unit(values: dict[str, object]) -> None:
    # A bare number is bytes to Kubernetes: a 20-byte home.
    _refused(values)


def test_accepts_a_quantity_with_a_unit() -> None:
    render({"persistence": {"workspace": {"size": "1.5Gi"}}})


@pytest.mark.parametrize("key", ["api", "metrics"])
def test_refuses_a_privileged_listener_port(key: str) -> None:
    # The API binds as UID 10001 with every capability dropped.
    _refused({key: {"port": 80}})


def test_accepts_a_low_service_port() -> None:
    render({"service": {"port": 80}, "api": {"port": 1024}})


@pytest.mark.parametrize(
    ("key", "value"),
    [("existingClaim", "my-home"), ("size", "20Gi"), ("storageClass", "fast"), ("accessModes", ["ReadWriteOnce"])],
)
def test_refuses_the_single_home_volume_keys_naming_their_replacements(key: str, value: object) -> None:
    """The one-volume chart's keys are refused by a message naming the key, the two volumes that replaced it and the
    README's upgrade section, not by a generic schema error."""
    error = render_error({"persistence": {key: value}})
    assert SCHEMA_ERROR not in error
    assert f"persistence.{key} was removed" in error
    assert "persistence.config" in error
    assert "persistence.workspace" in error
    assert "Upgrading from 0.1" in error


@pytest.mark.parametrize("volume", ["config", "workspace"])
def test_refuses_an_unknown_volume_key(volume: str) -> None:
    _refused({"persistence": {volume: {"mountPath": "/data"}}})


def test_refuses_a_third_volume() -> None:
    _refused({"persistence": {"cache": {"enabled": True}}})


@pytest.mark.parametrize("volume", ["config", "workspace"])
def test_refuses_an_unknown_access_mode(volume: str) -> None:
    _refused({"persistence": {volume: {"accessModes": ["ReadOnlyMany"]}}})


TELEMETRY = {"enabled": True, "otlp": {"endpoint": "http://otel-collector.monitoring:4318"}}


@pytest.mark.parametrize("endpoint", ["", "otel-collector:4318", "grpc://otel:4317", "http://otel:4318,http://x"])
def test_refuses_telemetry_without_an_endpoint_it_can_use(endpoint: str) -> None:
    _refused({"telemetry": {"enabled": True, "otlp": {"endpoint": endpoint}}})


def test_refuses_an_unknown_telemetry_protocol() -> None:
    _refused({"telemetry": {**TELEMETRY, "otlp": {"endpoint": "http://otel:4317", "protocol": "http"}}})


@pytest.mark.parametrize("content", ["prompts", "responses", "toolDetails"])
def test_refuses_private_content_in_telemetry_unless_accepted(content: str) -> None:
    _refused({"telemetry": {**TELEMETRY, "content": {content: True}}})
    _refused({"telemetry": {**TELEMETRY, "acceptContent": False, "content": {content: True}}})
    render({"telemetry": {**TELEMETRY, "acceptContent": True, "content": {content: True}}})


@pytest.mark.parametrize(
    "attributes",
    [
        {"team": "a,b"},
        {"team": "a=b"},
        {"team": "a b"},
        {"team": "50%25"},
        {"team": "$(KLAUDE_POD_NAME)"},
        {"team": ""},
        {"a b": "x"},
        {"a=b": "x"},
        {"team": 1},
        {"service.name": "other"},
        {"k8s.namespace.name": "other"},
        {"k8s.pod.name": "other"},
        {"klaude.release": "other"},
        {"klaude.repository": "other"},
    ],
)
def test_refuses_resource_attributes_that_would_break_the_list(attributes: dict[str, object]) -> None:
    _refused({"telemetry": {**TELEMETRY, "resourceAttributes": attributes}})


def test_accepts_resource_attributes_of_the_documented_characters() -> None:
    render({"telemetry": {**TELEMETRY, "resourceAttributes": {"team.id": "platform-1", "owner": "a_b~c:d/e@f+g"}}})


PROMETHEUS = {"enabled": True, "export": "prometheus", "logs": False}


def test_accepts_prometheus_mode_without_an_endpoint() -> None:
    render({"telemetry": PROMETHEUS})


def test_refuses_an_unknown_telemetry_export() -> None:
    _refused({"telemetry": {**TELEMETRY, "export": "statsd"}})


@pytest.mark.parametrize(
    "values",
    [
        {"logs": True},
        {"traces": True},
        {"metrics": False},
        {"otlp": {"endpoint": "http://otel-collector.monitoring:4318"}},
        {"otlp": {"headersSecret": {"name": "otel"}}},
    ],
    ids=["logs", "traces", "no-metrics", "otlp.endpoint", "otlp.headersSecret"],
)
def test_refuses_what_prometheus_mode_would_not_send(values: dict[str, object]) -> None:
    """The collector takes metrics alone, and nothing leaves the pod for an OTLP endpoint."""
    _refused({"telemetry": {**PROMETHEUS, **values}})


def test_takes_prometheus_mode_switched_off_with_the_other_defaults() -> None:
    render({"telemetry": {"enabled": False, "export": "prometheus"}})


@pytest.mark.parametrize("port", [80, 1023, 4318, 65536, "9464"])
def test_refuses_a_scrape_port_the_collector_cannot_take(port: object) -> None:
    _refused({"telemetry": {**PROMETHEUS, "prometheus": {"port": port}}})


def test_refuses_a_collector_image_digest_that_is_no_digest() -> None:
    _refused({"telemetry": {"collector": {"image": {"digest": "latest"}}}})
