"""The rendered objects' shapes, through the real `helm template`."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from tests.chart.conftest import CHART, by_kind, notes, render, render_error
from tests.server.conftest import (
    DOCKER_DATA_MOUNT,
    DOCKER_DEVICE,
    DOCKER_DISK_COMMAND,
    DOCKER_HOST,
    DOCKER_MOUNTS,
    REPO_ROOT,
    SERVER_MOUNTS,
    SETUP_SIGNAL_DIR,
)

if TYPE_CHECKING:
    from pathlib import Path

CI_VALUES = sorted((CHART / "ci").glob("*.yaml"))
DEFAULT_KINDS = {"ServiceAccount", "PersistentVolumeClaim", "Service", "Deployment", "NetworkPolicy"}
CHART_VALUES: dict[str, Any] = yaml.safe_load((CHART / "values.yaml").read_text())


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (deployment,) = by_kind(docs, "Deployment")
    pod: dict[str, Any] = deployment["spec"]["template"]["spec"]
    return pod


def _container(pod: dict[str, Any], name: str) -> dict[str, Any]:
    (container,) = [c for c in pod["initContainers"] + pod["containers"] if c["name"] == name]
    found: dict[str, Any] = container
    return found


def _env(container: dict[str, Any]) -> dict[str, Any]:
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def _mounts(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {m["name"]: m for m in container["volumeMounts"]}


# -- A1: which objects ------------------------------------------------------------


def test_defaults_render_exactly_the_base_objects() -> None:
    # One PersistentVolumeClaim per volume: config and workspace.
    assert sorted(d["kind"] for d in render()) == sorted([*DEFAULT_KINDS, "PersistentVolumeClaim"])


@pytest.mark.parametrize("values_file", CI_VALUES, ids=[p.name for p in CI_VALUES])
def test_ci_values_render_only_known_kinds(values_file: Path) -> None:
    kinds = {d["kind"] for d in render(yaml.safe_load(values_file.read_text()))}
    assert kinds <= DEFAULT_KINDS | {"PodMonitor", "ConfigMap"}
    assert not kinds & {"Ingress", "HTTPRoute", "Gateway", "PrometheusRule"}


def test_every_object_carries_the_labels_and_full_name() -> None:
    for doc in render(release="demo"):
        labels = doc["metadata"]["labels"]
        assert labels["app.kubernetes.io/name"] == "klaude"
        assert labels["app.kubernetes.io/instance"] == "demo"
        assert labels["app.kubernetes.io/managed-by"] == "Helm"
        assert labels["app.kubernetes.io/version"] == "0.0.0"
        assert labels["helm.sh/chart"] == "klaude-0.0.0"
        assert doc["metadata"]["name"].startswith("demo-klaude")


@pytest.mark.parametrize(
    ("release", "values", "fullname"),
    [
        ("demo", {}, "demo-klaude"),
        ("my-klaude", {}, "my-klaude"),
        ("demo", {"nameOverride": "assistant"}, "demo-assistant"),
        ("demo", {"fullnameOverride": "assistant"}, "assistant"),
    ],
)
def test_full_name(release: str, values: dict[str, object], fullname: str) -> None:
    (service,) = by_kind(render(values, release=release), "Service")
    assert service["metadata"]["name"] == fullname


# -- A2: sign-in routes off by default -------------------------------------------------


def test_sign_in_off_by_default() -> None:
    api = _container(_pod(render()), "api")
    assert _env(api)["KLAUDE_API_SIGN_IN"] == "false"
    mounts = _mounts(api)
    assert mounts["config"] == {
        "name": "config",
        "mountPath": "/home/claude/.claude",
        "subPath": ".claude",
        "readOnly": True,
    }
    assert "claude" not in mounts
    assert "workspace" not in mounts


def test_sign_in_on() -> None:
    api = _container(_pod(render({"api": {"signIn": {"enabled": True}}})), "api")
    assert _env(api)["KLAUDE_API_SIGN_IN"] == "true"
    mounts = _mounts(api)
    assert mounts["config"]["readOnly"] is False
    assert "workspace" not in mounts
    assert mounts["claude"] == {"name": "claude", "mountPath": "/opt/klaude/claude", "readOnly": True}


EMAIL_ENV = "KLAUDE_API_SIGN_IN_EMAIL"


def _sign_in_env(sign_in: dict[str, object]) -> dict[str, Any]:
    return _env(_container(_pod(render({"api": {"signIn": sign_in}})), "api"))


def test_no_sign_in_email_by_default() -> None:
    assert EMAIL_ENV not in _sign_in_env({"enabled": True})


def test_sign_in_email() -> None:
    assert _sign_in_env({"enabled": True, "email": "someone@example.com"})[EMAIL_ENV] == "someone@example.com"


def test_sign_in_email_from_a_secret() -> None:
    env = _sign_in_env({"enabled": True, "emailSecret": {"name": "sign-in"}})
    assert env[EMAIL_ENV] == {"secretKeyRef": {"name": "sign-in", "key": "email"}}


@pytest.mark.parametrize("email", [{"email": "someone@example.com"}, {"emailSecret": {"name": "sign-in"}}])
def test_sign_in_email_is_not_passed_with_sign_in_off(email: dict[str, object]) -> None:
    assert EMAIL_ENV not in _sign_in_env(email)


def test_the_server_container_gets_no_sign_in_email() -> None:
    pod = _pod(render({"api": {"signIn": {"enabled": True, "email": "someone@example.com"}}}))
    assert "someone@example.com" not in json.dumps(_container(pod, "server"))


def test_refuses_two_sources_of_the_sign_in_email() -> None:
    sign_in = {"enabled": True, "email": "someone@example.com", "emailSecret": {"name": "sign-in"}}
    assert "set one" in render_error({"api": {"signIn": sign_in}})


# -- A4: pod shape and security ------------------------------------------------------


def test_one_replica_recreated() -> None:
    (deployment,) = by_kind(render(), "Deployment")
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}


def test_the_pod_outlasts_every_wait_of_the_entrypoint_s_stop() -> None:
    """A server killed before Claude Code frees its folder leaves that folder refused at the next start.

    The entrypoint's stop waits, in order, are each top-level `wait_at_most`: the servers' (its stop_limit), then the
    log's. The pod's grace period must outlast their sum, or the kubelet kills what the entrypoint still waits for.
    """
    entrypoint = (REPO_ROOT / "images" / "server" / "entrypoint.sh").read_text()
    stop_limit = re.search(r"^stop_limit=(\d+)$", entrypoint, re.MULTILINE)
    assert stop_limit is not None
    waits = re.findall(r'^wait_at_most "?(\$stop_limit|\d+)"? ', entrypoint, re.MULTILINE)
    assert "$stop_limit" in waits
    total = sum(int(stop_limit[1]) if wait == "$stop_limit" else int(wait) for wait in waits)
    assert _pod(render())["terminationGracePeriodSeconds"] > total


def test_pod_security() -> None:
    pod = _pod(render())
    assert pod["securityContext"] == {
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "runAsNonRoot": True,
        "fsGroup": 10001,
        "fsGroupChangePolicy": "OnRootMismatch",
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "runtimeClassName" not in pod
    (account,) = by_kind(render(), "ServiceAccount")
    assert account["automountServiceAccountToken"] is False
    assert pod["serviceAccountName"] == account["metadata"]["name"]


@pytest.mark.parametrize("name", ["volumes", "install", "api", "server"])
def test_container_security(name: str) -> None:
    security = _container(_pod(render()), name)["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["capabilities"] == {"drop": ["ALL"]}
    assert security["readOnlyRootFilesystem"] is True


def test_containers_in_order() -> None:
    pod = _pod(render())
    assert [c["name"] for c in pod["initContainers"]] == ["volumes", "install", "api"]
    assert [c["name"] for c in pod["containers"]] == ["server"]
    assert [c.get("restartPolicy") for c in pod["initContainers"]] == [None, None, "Always"]


def test_memory_limits_never_step_down() -> None:
    for values, expected in (
        ({}, ["256Mi", "256Mi", "1Gi", "4Gi"]),
        (_docker(storage=BLOCK), ["256Mi", "256Mi", "256Mi", "1Gi", "4Gi", "4Gi"]),
    ):
        pod = _pod(render(values))
        limits = [c["resources"]["limits"]["memory"] for c in pod["initContainers"] + pod["containers"]]
        assert limits == expected


def test_every_container_requests_cpu_and_memory() -> None:
    """A namespace with a quota on them refuses a pod with a container that does not."""
    pod = _pod(render(_docker(storage=BLOCK)))
    for container in pod["initContainers"] + pod["containers"]:
        assert {"cpu", "memory"} <= container["resources"]["requests"].keys(), container["name"]


def test_the_server_claims_none_of_the_nodes_disk() -> None:
    assert _container(_pod(render()), "server")["resources"] == {
        "requests": {"cpu": "250m", "memory": "1Gi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    }


def test_api_probes_are_health_not_sign_in() -> None:
    api = _container(_pod(render()), "api")
    assert api["readinessProbe"] == {"httpGet": {"path": "/healthz", "port": "http"}, "periodSeconds": 10}
    assert api["livenessProbe"] == {
        "httpGet": {"path": "/healthz", "port": "http"},
        "periodSeconds": 30,
        "failureThreshold": 3,
    }
    assert {p["name"]: p["containerPort"] for p in api["ports"]} == {"http": 8080, "metrics": 9090}


def test_server_has_no_probes_and_runs_the_image_command() -> None:
    server = _container(_pod(render()), "server")
    assert not {"readinessProbe", "livenessProbe", "startupProbe", "command", "args"} & server.keys()


def test_volumes() -> None:
    pod = _pod(render())
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["config"]["persistentVolumeClaim"] == {"claimName": "t-klaude-config"}
    assert volumes["workspace"]["persistentVolumeClaim"] == {"claimName": "t-klaude-workspace"}
    assert volumes["claude"]["emptyDir"] == {"sizeLimit": "1Gi"}
    assert volumes["run"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}
    assert volumes["api-tmp"]["emptyDir"] == {"sizeLimit": "64Mi"}
    assert volumes["setup-signal"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Mi"}
    assert len(volumes) == 6
    install = _mounts(_container(pod, "install"))
    assert install == {"claude": {"name": "claude", "mountPath": "/opt/klaude/claude"}}


def test_the_server_mounts_what_the_image_is_tested_on() -> None:
    """tests/server lays these volumes out for the real server image, and checks klaude-prepare-volumes makes each
    sub-path."""
    mounts = _container(_pod(render()), "server")["volumeMounts"]
    assert mounts[-1] == {"name": "claude", "mountPath": "/opt/klaude/claude", "readOnly": True}
    assert [(m["name"], m.get("subPath", ""), m["mountPath"]) for m in mounts[:-1]] == list(SERVER_MOUNTS)


@pytest.mark.parametrize("sign_in", [False, True])
def test_the_api_signals_the_server_through_a_memory_volume(sign_in: bool) -> None:
    """A file event on the config volume may not cross containers (VM runtimes); one in memory does. The API writes the
    signal only when its sign-in is on; the server only watches it."""
    pod = _pod(render({"api": {"signIn": {"enabled": sign_in}}}))
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["setup-signal"]["emptyDir"]["medium"] == "Memory"
    api = _container(pod, "api")
    assert _env(api)["KLAUDE_API_SETUP_SIGNAL_DIR"] == SETUP_SIGNAL_DIR
    assert _mounts(api)["setup-signal"] == {
        "name": "setup-signal",
        "mountPath": SETUP_SIGNAL_DIR,
        "readOnly": not sign_in,
    }
    assert _mounts(_container(pod, "server"))["setup-signal"] == {
        "name": "setup-signal",
        "mountPath": SETUP_SIGNAL_DIR,
        "readOnly": True,
    }


def test_the_volumes_container_sees_both_volumes_whole() -> None:
    volumes = _container(_pod(render()), "volumes")
    assert volumes["command"] == ["/usr/local/bin/klaude-prepare-volumes"]
    assert volumes["volumeMounts"] == [
        {"name": "config", "mountPath": "/volumes/config"},
        {"name": "workspace", "mountPath": "/volumes/workspace"},
    ]


def test_service_targets_the_api() -> None:
    (service,) = by_kind(render(), "Service")
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["ports"] == [{"name": "http", "port": 80, "targetPort": 8080, "protocol": "TCP"}]
    assert service["spec"]["selector"] == {"app.kubernetes.io/name": "klaude", "app.kubernetes.io/instance": "t"}


def test_service_target_port_is_the_api_port_number() -> None:
    """A number: before 1.33 a named targetPort never resolves against a native sidecar's ports."""
    (service,) = by_kind(render({"api": {"port": 8181}}), "Service")
    (port,) = service["spec"]["ports"]
    assert type(port["targetPort"]) is int
    assert port["targetPort"] == 8181
    api = _container(_pod(render({"api": {"port": 8181}})), "api")
    assert {"name": "http", "containerPort": 8181, "protocol": "TCP"} in api["ports"]


def test_service_publishes_the_pod_while_not_ready() -> None:
    """The API stays reachable while the server container restarts (pod readiness needs every container)."""
    (service,) = by_kind(render(), "Service")
    assert service["spec"]["publishNotReadyAddresses"] is True


def test_one_port_for_api_and_metrics_is_refused() -> None:
    assert "api.port and metrics.port must differ" in render_error({"metrics": {"port": 8080}})


@pytest.mark.parametrize(
    ("values", "name"),
    [
        ({}, "CLAUDE_CONFIG_DIR"),
        ({}, "KLAUDE_NAME"),
        ({}, "KLAUDE_ANYTHING_ELSE"),
        ({}, "KLAUDE_MCP_SERVERS"),
        ({"git": {"authorName": "alice"}}, "GIT_COMMITTER_NAME"),
        ({"git": {"authorEmail": "alice@example.com"}}, "GIT_AUTHOR_EMAIL"),
        ({"git": {"tokenSecret": {"name": "gh", "key": "pat"}}}, "GH_TOKEN"),
        ({"telemetry": {"enabled": True, "otlp": {"endpoint": "http://otel:4318"}}}, "OTEL_RESOURCE_ATTRIBUTES"),
        ({"telemetry": {"enabled": True, "otlp": {"endpoint": "http://otel:4318"}}}, "CLAUDE_CODE_ENABLE_TELEMETRY"),
        ({"telemetry": {"enabled": True, "otlp": {"endpoint": "http://otel:4318"}}}, "OTEL_LOG_USER_PROMPTS"),
        (
            {"telemetry": {"enabled": True, "otlp": {"endpoint": "http://otel:4318", "headersSecret": {"name": "o"}}}},
            "OTEL_EXPORTER_OTLP_HEADERS",
        ),
    ],
)
def test_extra_env_cannot_override_what_the_chart_sets(values: dict[str, object], name: str) -> None:
    error = render_error({**values, "server": {"extraEnv": [{"name": name, "value": "x"}]}})
    assert f"server.extraEnv must not set {name}" in error


def test_extra_env_may_set_a_git_name_the_chart_leaves_unset() -> None:
    server = _container(_pod(render({"server": {"extraEnv": [{"name": "GH_TOKEN", "value": "x"}]}})), "server")
    assert server["env"][-1] == {"name": "GH_TOKEN", "value": "x"}


# -- Docker --------------------------------------------------------------------------------


def _docker(**values: object) -> dict[str, object]:
    return {"docker": {"enabled": True, "acceptPrivileged": True, **values}}


def _table(container: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(m["name"], m.get("subPath", ""), m["mountPath"]) for m in container["volumeMounts"]]


BLOCK = {"kind": "ephemeral", "size": "50Gi", "storageClass": "fast", "volumeMode": "Block"}


def test_no_docker_by_default() -> None:
    assert "docker" not in yaml.safe_dump_all(render()).lower()


def test_the_docker_sidecar() -> None:
    """tests/server/test_docker.py runs this script with these mounts, in this image."""
    pod = _pod(render(_docker()))
    # Not an init container: the server would not start without its image.
    assert [c["name"] for c in pod["containers"]] == ["docker", "server"]
    sidecar = _container(pod, "docker")
    assert _table(sidecar) == list(DOCKER_MOUNTS)
    image = CHART_VALUES["docker"]["image"]
    assert sidecar == {
        "name": "docker",
        "image": f"docker:{image['tag']}@{image['digest']}",
        "imagePullPolicy": "IfNotPresent",
        "command": ["/bin/sh", "-c", (CHART / "files" / "dockerd.sh").read_text()],
        "volumeMounts": sidecar["volumeMounts"],
        "securityContext": {"privileged": True, "runAsUser": 0, "runAsGroup": 0, "runAsNonRoot": False},
        "resources": {
            "requests": {"cpu": "250m", "memory": "512Mi", "ephemeral-storage": "20Gi"},
            "limits": {"memory": "4Gi"},
        },
    }


def test_kubectl_takes_the_server_unless_told_otherwise() -> None:
    def annotations(values: dict[str, object]) -> object:
        (deployment,) = by_kind(render(values), "Deployment")
        return deployment["spec"]["template"]["metadata"].get("annotations")

    key = "kubectl.kubernetes.io/default-container"
    assert annotations({}) is None
    assert annotations({**_docker(), "podAnnotations": {"a": "1"}}) == {"a": "1", key: "server"}
    assert annotations({**_docker(), "podAnnotations": {key: "docker"}}) == {key: "docker"}


@pytest.mark.parametrize(
    ("values", "requested"),
    [
        ({"storage": {"size": "5Gi"}}, "5Gi"),
        ({"resources": None}, "20Gi"),
        ({"resources": {"requests": {"ephemeral-storage": "1Gi"}}}, "1Gi"),
        ({"resources": {"limits": {"ephemeral-storage": "30Gi"}}}, None),
        ({"storage": {"kind": "ephemeral"}}, None),
    ],
)
def test_docker_requests_the_node_disk_it_may_fill(values: dict[str, object], requested: str | None) -> None:
    resources = _container(_pod(render(_docker(**values))), "docker")["resources"]
    assert resources["requests"].get("ephemeral-storage") == requested


def test_the_kubelet_leaves_the_docker_script_as_it_is() -> None:
    """It expands $(NAME) and $$ in a command."""
    script = (CHART / "files" / "dockerd.sh").read_text()
    assert not re.search(r"\$\$|\$\([A-Za-z_.-][\w.-]*\)", script)


def test_the_server_uses_the_docker_sidecar() -> None:
    server = _container(_pod(render(_docker())), "server")
    assert _env(server)["DOCKER_HOST"] == DOCKER_HOST
    assert _table(server)[-1] == ("docker-run", "", "/run/klaude-docker")
    assert "privileged" not in server["securityContext"]


def test_docker_keeps_its_data_on_an_empty_dir() -> None:
    volumes = _volumes(_docker(storage={"size": "5Gi"}))
    assert volumes["docker-run"] == {"name": "docker-run", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}
    assert volumes["docker-data"] == {"name": "docker-data", "emptyDir": {"sizeLimit": "5Gi"}}


def test_docker_keeps_its_data_on_a_volume_of_its_own() -> None:
    docs = render(_docker(storage={"kind": "ephemeral"}))
    volumes = {v["name"]: v for v in _pod(docs)["volumes"]}
    assert volumes["docker-data"]["ephemeral"]["volumeClaimTemplate"]["spec"] == {
        "accessModes": ["ReadWriteOnce"],
        "volumeMode": "Filesystem",
        "resources": {"requests": {"storage": "20Gi"}},
    }
    assert _table(_container(_pod(docs), "docker")) == list(DOCKER_MOUNTS)
    assert "docker-disk" not in [c["name"] for c in _pod(docs)["initContainers"]]


def test_docker_formats_and_mounts_a_raw_volume() -> None:
    pod = _pod(render(_docker(storage=BLOCK)))
    assert [c["name"] for c in pod["initContainers"]] == ["volumes", "install", "docker-disk", "api"]
    (volume,) = [v for v in pod["volumes"] if v["name"] == "docker-data"]
    assert volume["ephemeral"]["volumeClaimTemplate"]["spec"] == {
        "accessModes": ["ReadWriteOnce"],
        "volumeMode": "Block",
        "storageClassName": "fast",
        "resources": {"requests": {"storage": "50Gi"}},
    }
    device = [{"name": "docker-data", "devicePath": DOCKER_DEVICE}]
    disk = _container(pod, "docker-disk")
    assert disk == {
        "name": "docker-disk",
        "image": _container(pod, "server")["image"],
        "imagePullPolicy": "IfNotPresent",
        "command": list(DOCKER_DISK_COMMAND),
        "volumeDevices": device,
        "securityContext": {
            "runAsUser": 0,
            "runAsGroup": 0,
            "runAsNonRoot": False,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": CHART_VALUES["install"]["resources"],
    }
    sidecar = _container(pod, "docker")
    assert sidecar["volumeDevices"] == device
    assert _table(sidecar) == [mount for mount in DOCKER_MOUNTS if mount != DOCKER_DATA_MOUNT]


@pytest.mark.parametrize("values", [{}, {"runtimeClassName": "isolated"}], ids=["no-runtime-class", "runtime-class"])
def test_docker_needs_the_privilege_accepted(values: dict[str, object]) -> None:
    """A RuntimeClass's name says nothing about whose kernel it runs on."""
    error = render_error({**values, "docker": {"enabled": True}})
    assert "docker.enabled runs a privileged container" in error
    assert "Set docker.acceptPrivileged: true to accept that, and use a VM-isolated runtimeClassName." in error


@pytest.mark.parametrize("storage", [{"storageClass": "fast"}, {"volumeMode": "Block"}])
def test_refuses_docker_storage_settings_an_empty_dir_ignores(storage: dict[str, object]) -> None:
    assert "need docker.storage.kind: ephemeral" in render_error(_docker(storage=storage))


def test_extra_env_may_name_a_docker_host_only_without_the_sidecar() -> None:
    extra = {"server": {"extraEnv": [{"name": "DOCKER_HOST", "value": "tcp://docker.example.com:2376"}]}}
    assert "server.extraEnv must not set DOCKER_HOST" in render_error({**extra, **_docker()})
    render(extra)


def test_the_docker_client_and_daemon_are_one_version() -> None:
    (client,) = re.findall(
        r"^FROM docker:(\S+)-cli@sha256:\S+ AS docker$", (REPO_ROOT / "Dockerfile").read_text(), re.M
    )
    assert CHART_VALUES["docker"]["image"]["tag"] == f"{client}-dind"


# -- A5: persistence -------------------------------------------------------------------


def _claims(values: dict[str, object] | None = None) -> dict[str, dict[str, Any]]:
    return {claim["metadata"]["name"]: claim for claim in by_kind(render(values), "PersistentVolumeClaim")}


def _volumes(values: dict[str, object] | None = None) -> dict[str, dict[str, Any]]:
    return {v["name"]: v for v in _pod(render(values))["volumes"]}


def test_default_claims_are_two_and_kept_on_uninstall() -> None:
    claims = _claims()
    assert sorted(claims) == ["t-klaude-config", "t-klaude-workspace"]
    for claim in claims.values():
        assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
        assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
        assert "storageClassName" not in claim["spec"]
        assert claim["metadata"]["labels"]["app.kubernetes.io/instance"] == "t"
    assert claims["t-klaude-config"]["spec"]["resources"] == {"requests": {"storage": "10Gi"}}
    assert claims["t-klaude-workspace"]["spec"]["resources"] == {"requests": {"storage": "20Gi"}}


def test_each_volume_is_configured_on_its_own() -> None:
    claims = _claims(
        {
            "persistence": {
                "config": {"storageClass": "fast", "size": "1Gi", "accessModes": ["ReadWriteOncePod"]},
                "workspace": {"storageClass": "shared", "size": "100Gi", "accessModes": ["ReadWriteMany"]},
            }
        }
    )
    assert {name: claim["spec"] for name, claim in claims.items()} == {
        "t-klaude-config": {
            "accessModes": ["ReadWriteOncePod"],
            "storageClassName": "fast",
            "resources": {"requests": {"storage": "1Gi"}},
        },
        "t-klaude-workspace": {
            "accessModes": ["ReadWriteMany"],
            "storageClassName": "shared",
            "resources": {"requests": {"storage": "100Gi"}},
        },
    }


@pytest.mark.parametrize(("volume", "other"), [("config", "workspace"), ("workspace", "config")])
def test_an_existing_claim_is_mounted_and_only_the_other_created(volume: str, other: str) -> None:
    values: dict[str, object] = {"persistence": {volume: {"existingClaim": f"my-{volume}"}}}
    assert sorted(_claims(values)) == [f"t-klaude-{other}"]
    volumes = _volumes(values)
    assert volumes[volume]["persistentVolumeClaim"] == {"claimName": f"my-{volume}"}
    assert volumes[other]["persistentVolumeClaim"] == {"claimName": f"t-klaude-{other}"}


@pytest.mark.parametrize(("volume", "other"), [("config", "workspace"), ("workspace", "config")])
def test_a_disabled_volume_is_an_empty_dir_of_its_size(volume: str, other: str) -> None:
    values: dict[str, object] = {"persistence": {volume: {"enabled": False, "size": "3Gi"}}}
    assert sorted(_claims(values)) == [f"t-klaude-{other}"]
    volumes = _volumes(values)
    assert volumes[volume] == {"name": volume, "emptyDir": {"sizeLimit": "3Gi"}}
    assert "persistentVolumeClaim" in volumes[other]


@pytest.mark.parametrize("volume", ["config", "workspace"])
def test_an_existing_claim_on_a_disabled_volume_is_refused(volume: str) -> None:
    """Never a silent emptyDir in place of the claim the values name."""
    error = render_error({"persistence": {volume: {"enabled": False, "existingClaim": "mine"}}})
    assert f"persistence.{volume}.existingClaim is set but persistence.{volume}.enabled is false" in error


# -- A6: the environment contract ------------------------------------------------------------


def test_install_env_from_claude_code_values() -> None:
    install = _container(_pod(render()), "install")
    assert install["command"] == ["/usr/local/bin/klaude-install-claude"]
    code = CHART_VALUES["claudeCode"]
    assert _env(install) == {
        "KLAUDE_CLAUDE_VERSION": code["version"],
        "KLAUDE_CLAUDE_SHA256_AMD64": code["sha256"]["amd64"],
        "KLAUDE_CLAUDE_SHA256_ARM64": code["sha256"]["arm64"],
        "KLAUDE_CLAUDE_DOWNLOAD_BASE_URL": code["downloadBaseUrl"],
    }


def test_install_env_omits_an_unset_checksum() -> None:
    install = _container(_pod(render({"claudeCode": {"sha256": {"arm64": None}}})), "install")
    assert "KLAUDE_CLAUDE_SHA256_ARM64" not in _env(install)


def test_api_env() -> None:
    api = _container(_pod(render({"api": {"port": 8081}, "metrics": {"port": 9091}})), "api")
    assert _env(api) == {
        "KLAUDE_API_PORT": "8081",
        "KLAUDE_API_METRICS_PORT": "9091",
        "KLAUDE_API_CLAUDE_HOME": "/home/claude",
        "KLAUDE_API_CLAUDE_CONFIG_DIR": "/home/claude/.claude",
        "KLAUDE_API_SIGN_IN": "false",
        "KLAUDE_API_POD_IPS": {"fieldRef": {"fieldPath": "status.podIPs"}},
        "KLAUDE_API_ALLOWED_HOSTS": "t-klaude,t-klaude.default.svc,t-klaude.default.svc.cluster.local",
        "KLAUDE_API_SETUP_SIGNAL_DIR": "/run/klaude-setup",
    }


def test_the_api_reads_the_repositories_status_and_cannot_write_it() -> None:
    api = _container(_pod(render({"repositories": [{"url": APP}]})), "api")
    assert _env(api)["KLAUDE_API_REPOSITORY_STATUS_DIR"] == "/run/klaude/status"
    assert _mounts(api)["run"] == {"name": "run", "mountPath": "/run/klaude", "readOnly": True}
    assert "run" not in _mounts(_container(_pod(render()), "api"))


def test_min_free_space() -> None:
    server = _container(_pod(render({"server": {"minFreeSpace": "500Mi"}})), "server")
    assert _env(server)["KLAUDE_MIN_FREE_SPACE"] == "500Mi"


REPOSITORY = {"repositories": [{"url": "https://github.com/example/app.git"}]}


@pytest.mark.parametrize("size", ["2Gi", "1Gi", "2147M", "0.5Gi", "2047Mi"])
@pytest.mark.parametrize("enabled", [True, False])
def test_refuses_a_min_free_space_the_workspace_can_never_have(size: str, enabled: bool) -> None:
    volume = {"persistence": {"workspace": {"size": size, "enabled": enabled}}}
    error = render_error({**REPOSITORY, **volume})
    assert f"server.minFreeSpace (2Gi) must be less than persistence.workspace.size ({size})" in error
    # Without repositories nothing checks the space.
    render(volume)


@pytest.mark.parametrize("workspace", [{"size": "2148M"}, {"size": "1Ti"}, {"size": "1Gi", "existingClaim": "mine"}])
def test_takes_a_min_free_space_the_workspace_may_have(workspace: dict[str, object]) -> None:
    """The chart does not know the size of a claim that is not its own."""
    render({**REPOSITORY, "persistence": {"workspace": workspace}})


def test_api_allowed_hosts_are_the_service_names_then_the_installer_hosts() -> None:
    """The Service's three DNS names in the release's namespace and cluster domain, then api.allowedHosts."""
    docs = render(
        {
            "clusterDomain": "cluster.example",
            "api": {"allowedHosts": ["api.example.test", "192.0.2.10", "2001:db8::10"]},
        },
        release="r",
        namespace="tools",
    )
    (service,) = by_kind(docs, "Service")
    name = service["metadata"]["name"]
    assert _env(_container(_pod(docs), "api"))["KLAUDE_API_ALLOWED_HOSTS"] == ",".join(
        [
            name,
            f"{name}.tools.svc",
            f"{name}.tools.svc.cluster.example",
            "api.example.test",
            "192.0.2.10",
            "2001:db8::10",
        ]
    )


def test_api_allowed_hosts_omit_service_dot_namespace() -> None:
    """<service>.<namespace> is no allowed host: with a namespace that is a public top-level domain it is a
    registrable internet name, which its owner could re-point at the API (DNS rebinding)."""
    docs = render({}, release="r", namespace="ai")
    (service,) = by_kind(docs, "Service")
    hosts = _env(_container(_pod(docs), "api"))["KLAUDE_API_ALLOWED_HOSTS"].split(",")
    assert f"{service['metadata']['name']}.ai" not in hosts


VERSION = CHART_VALUES["claudeCode"]["version"].replace(".", "-")


@pytest.mark.parametrize(
    ("name", "rendered"),
    [
        (None, "klaude"),
        ("klaude-{version}", f"klaude-{VERSION}"),
        ("{namespace}-{release}", "tools-r-1"),
        ("a" * 63, "a" * 63),
    ],
)
def test_one_name_for_the_machine_and_the_sessions(name: str | None, rendered: str) -> None:
    pod = _pod(render({} if name is None else {"name": name}, release="r.1", namespace="tools"))
    assert pod["hostname"] == rendered
    assert _env(_container(pod, "server"))["KLAUDE_NAME"] == rendered


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("klaude-{node}", "{node} is not known when the chart is rendered; {version}, {release} and {namespace} are"),
        ("{pod}", "{pod} is not known when the chart is rendered"),
        ("klaude-{Version}", "{Version} is no placeholder; {version}, {release} and {namespace} are"),
        ("{}", "{} is no placeholder"),
        ("Klaude", '"Klaude" is no machine name'),
        ("klaude-", '"klaude-" is no machine name'),
        ("my klaude", '"my klaude" is no machine name'),
        ("{release", '"{release" is no machine name'),
        ("a" * 64, "at most 63 characters"),
        ("a" * 58 + "-{version}", f"{'a' * 58}-{VERSION}"),
    ],
)
def test_refuses_a_name_that_is_no_machine_name(name: str, reason: str) -> None:
    assert reason in render_error({"name": name})


def test_runtime_class() -> None:
    assert _pod(render({"runtimeClassName": "isolated"}))["runtimeClassName"] == "isolated"


def test_server_env_defaults() -> None:
    server = _container(_pod(render()), "server")
    assert server["env"] == [
        {"name": "CLAUDE_CONFIG_DIR", "value": "/home/claude/.claude"},
        {"name": "KLAUDE_NAME", "value": "klaude"},
        {"name": "KLAUDE_REPOSITORIES", "value": "[]"},
        {"name": "KLAUDE_SESSIONS_PER_REPOSITORY", "value": "4"},
        {"name": "KLAUDE_MIN_FREE_SPACE", "value": "2Gi"},
        {"name": "KLAUDE_MCP_SERVERS", "value": "{}"},
    ]


APP = "https://github.com/example/app.git"


def _repositories(values: dict[str, object]) -> tuple[str, list[dict[str, str]]]:
    """KLAUDE_REPOSITORIES as rendered, and parsed."""
    text = _env(_container(_pod(render(values)), "server"))["KLAUDE_REPOSITORIES"]
    parsed: list[dict[str, str]] = json.loads(text)
    return text, parsed


def test_repositories_with_their_defaults_filled_in() -> None:
    _, repositories = _repositories(
        {
            "setup": "make setup",
            "repositories": [
                {"url": APP},
                {"url": "https://git.example.com:8443/example/docs/", "name": "handbook", "setup": "npm ci\n"},
                {"url": "https://github.com/example/plain", "setup": ""},
            ],
        }
    )
    assert repositories == [
        {"name": "app", "url": APP, "setup": "make setup"},
        {"name": "handbook", "url": "https://git.example.com:8443/example/docs/", "setup": "npm ci\n"},
        {"name": "plain", "url": "https://github.com/example/plain", "setup": ""},
    ]


def test_a_setup_script_reaches_the_server_as_written() -> None:
    """Kubernetes expands $(VAR) and $$ in an environment value, so none may be left in it."""
    script = "echo \"$(pwd)\" $$ '$HOME' \\$x <&1 >é\n"
    text, (repository,) = _repositories({"repositories": [{"url": APP, "setup": script}]})
    assert repository["setup"] == script
    assert "$" not in text


def test_refuses_two_repositories_of_one_name() -> None:
    other = "https://git.example.com/other/app"
    for second in ({"url": other}, {"url": "https://git.example.com/other/x", "name": "app"}):
        error = render_error({"repositories": [{"url": APP}, second]})
        assert f"{APP} and {second['url']} are both named" in error


@pytest.mark.parametrize("last", ["~example", ".github", "a%20b", "a+b", "a" * 64, ".git"])
def test_refuses_a_url_whose_last_part_is_no_folder_name(last: str) -> None:
    url = f"https://github.com/example/{last}"
    assert f"from {url}, is no folder name: set the repository's name" in render_error({"repositories": [{"url": url}]})
    render({"repositories": [{"url": url, "name": "app"}]})


@pytest.mark.parametrize("name", ["a..b", "a.", "a.lock"])
def test_refuses_a_repository_name_git_cannot_record(name: str) -> None:
    for repository in ({"url": f"https://github.com/example/{name}"}, {"url": APP, "name": name}):
        assert f'git takes no name like "{name}"' in render_error({"repositories": [repository]})


def test_mcp_servers_json() -> None:
    values = {
        "mcpServers": {
            "tools": {"url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer ${TOOLS_API_KEY}"}},
            "docs": {"url": "https://docs.example.com/mcp"},
        }
    }
    server = _container(_pod(render(values)), "server")
    assert json.loads(_env(server)["KLAUDE_MCP_SERVERS"]) == {
        "tools": {
            "type": "http",
            "url": "https://mcp.example.com/mcp",
            "headers": {"Authorization": "Bearer ${TOOLS_API_KEY}"},
        },
        "docs": {"type": "http", "url": "https://docs.example.com/mcp"},
    }


def test_git_identity_token_and_extra_env_last() -> None:
    values = {
        "git": {
            "authorName": "Alice Example",
            "authorEmail": "alice@example.com",
            "tokenSecret": {"name": "gh", "key": "pat"},
        },
        "server": {
            "extraEnv": [
                {"name": "A", "value": "1"},
                {"name": "B", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
            ]
        },
    }
    server = _container(_pod(render(values)), "server")
    token = {"secretKeyRef": {"name": "gh", "key": "pat"}}
    assert server["env"][6:] == [
        {"name": "GIT_AUTHOR_NAME", "value": "Alice Example"},
        {"name": "GIT_COMMITTER_NAME", "value": "Alice Example"},
        {"name": "GIT_AUTHOR_EMAIL", "value": "alice@example.com"},
        {"name": "GIT_COMMITTER_EMAIL", "value": "alice@example.com"},
        {"name": "GH_TOKEN", "valueFrom": token},
        {"name": "GITHUB_TOKEN", "valueFrom": token},
        {"name": "A", "value": "1"},
        {"name": "B", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
    ]


@pytest.mark.parametrize("name", ["install", "api", "server"])
def test_image_tag_defaults_to_app_version(name: str) -> None:
    image = _container(_pod(render()), name)["image"]
    repository = "klaude-api" if name == "api" else "klaude-server"
    assert image == f"ghcr.io/mcurcio/{repository}:0.0.0"


def test_image_digest() -> None:
    digest = "sha256:" + "0" * 64
    pod = _pod(render({"server": {"image": {"tag": "1.2.3", "digest": digest}}, "api": {"image": {"digest": digest}}}))
    assert _container(pod, "server")["image"] == f"ghcr.io/mcurcio/klaude-server:1.2.3@{digest}"
    assert _container(pod, "install")["image"] == f"ghcr.io/mcurcio/klaude-server:1.2.3@{digest}"
    assert _container(pod, "api")["image"].endswith(f"@{digest}")


# -- NetworkPolicy and PodMonitor ----------------------------------------------------------------


def test_network_policy_admits_nothing_by_default() -> None:
    (policy,) = by_kind(render(), "NetworkPolicy")
    assert policy["spec"] == {
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "klaude", "app.kubernetes.io/instance": "t"}},
        "policyTypes": ["Ingress"],
        "ingress": [],
    }


def test_network_policy_peers() -> None:
    proxy = {"podSelector": {"matchLabels": {"app": "proxy"}}}
    scraper = {"namespaceSelector": {"matchLabels": {"name": "monitoring"}}}
    (policy,) = by_kind(render({"networkPolicy": {"apiFrom": [proxy], "metricsFrom": [scraper]}}), "NetworkPolicy")
    assert policy["spec"]["ingress"] == [
        {"from": [proxy], "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [scraper], "ports": [{"protocol": "TCP", "port": 9090}]},
    ]
    (policy,) = by_kind(render({"networkPolicy": {"metricsFrom": [scraper]}}), "NetworkPolicy")
    assert policy["spec"]["ingress"] == [{"from": [scraper], "ports": [{"protocol": "TCP", "port": 9090}]}]


def test_network_policy_disabled() -> None:
    assert not by_kind(render({"networkPolicy": {"enabled": False}}), "NetworkPolicy")


# The example in values.yaml's comment.
EGRESS = [
    {
        "to": [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
            }
        ],
        "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
    },
    {
        "to": [
            {
                "ipBlock": {
                    "cidr": "0.0.0.0/0",
                    "except": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"],
                }
            }
        ],
        "ports": [{"protocol": "TCP", "port": 443}],
    },
]


def test_network_policy_egress_is_exactly_the_rules() -> None:
    (policy,) = by_kind(render({"networkPolicy": {"egress": EGRESS}}), "NetworkPolicy")
    assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert policy["spec"]["egress"] == EGRESS
    assert policy["spec"]["ingress"] == []


def test_the_egress_example_in_the_values_is_the_one_tested() -> None:
    text = (CHART / "values.yaml").read_text()
    (example,) = re.findall(r"^  #   egress:\n((?:  #     .*\n)+)", text, re.M)
    assert yaml.safe_load(example.replace("  #", "")) == EGRESS
    readme = re.findall(r"^networkPolicy:\n  egress:\n(?:    .*\n)+", (CHART / "README.md").read_text(), re.M)
    assert [yaml.safe_load(block)["networkPolicy"]["egress"] for block in readme] == [EGRESS]


def test_refuses_egress_rules_without_the_policy() -> None:
    error = render_error({"networkPolicy": {"enabled": False, "egress": EGRESS}})
    assert "networkPolicy.egress is set but networkPolicy.enabled is false" in error


def test_pod_monitor() -> None:
    values = {"metrics": {"podMonitor": {"enabled": True, "interval": "30s", "labels": {"release": "prom"}}}}
    (monitor,) = by_kind(render(values), "PodMonitor")
    assert monitor["apiVersion"] == "monitoring.coreos.com/v1"
    assert monitor["metadata"]["labels"]["release"] == "prom"
    assert monitor["metadata"]["labels"]["app.kubernetes.io/instance"] == "t"
    assert monitor["spec"] == {
        "selector": {"matchLabels": {"app.kubernetes.io/name": "klaude", "app.kubernetes.io/instance": "t"}},
        "podMetricsEndpoints": [{"port": "metrics", "path": "/metrics", "interval": "30s"}],
    }


def test_pod_monitor_without_interval() -> None:
    (monitor,) = by_kind(render({"metrics": {"podMonitor": {"enabled": True}}}), "PodMonitor")
    assert monitor["spec"]["podMetricsEndpoints"] == [{"port": "metrics", "path": "/metrics"}]


AFFINITY = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {"matchExpressions": [{"key": "topology.kubernetes.io/zone", "operator": "In", "values": ["a"]}]}
            ]
        }
    }
}


def test_annotations_and_scheduling() -> None:
    values = {
        "deploymentAnnotations": {"a": "1"},
        "podAnnotations": {"b": "2"},
        "nodeSelector": {"kubernetes.io/arch": "arm64"},
        "tolerations": [{"key": "k", "operator": "Exists"}],
        "imagePullSecrets": [{"name": "creds"}],
        "podLabels": {"team": "dev"},
        "affinity": AFFINITY,
        "priorityClassName": "high",
    }
    (deployment,) = by_kind(render(values), "Deployment")
    assert deployment["metadata"]["annotations"] == {"a": "1"}
    assert deployment["spec"]["template"]["metadata"]["annotations"] == {"b": "2"}
    pod = deployment["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"kubernetes.io/arch": "arm64"}
    assert pod["tolerations"] == [{"key": "k", "operator": "Exists"}]
    assert pod["imagePullSecrets"] == [{"name": "creds"}]
    assert pod["affinity"] == AFFINITY
    assert pod["priorityClassName"] == "high"
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert labels["team"] == "dev"
    assert deployment["spec"]["selector"]["matchLabels"].items() <= labels.items()


@pytest.mark.parametrize("key", ["app.kubernetes.io/name", "app.kubernetes.io/instance"])
def test_pod_labels_cannot_change_the_selector(key: str) -> None:
    assert f"podLabels must not set {key}" in render_error({"podLabels": {key: "other"}})


def test_no_scheduling_extras_by_default() -> None:
    pod = _pod(render())
    assert "affinity" not in pod
    assert "priorityClassName" not in pod


# -- Usage telemetry (Claude Code's own OpenTelemetry export) -------------------------------------


COLLECTOR = "http://otel-collector.monitoring:4318"


def _telemetry(otlp: dict[str, object] | None = None, **values: object) -> dict[str, object]:
    return {"telemetry": {"enabled": True, "otlp": {"endpoint": COLLECTOR, **(otlp or {})}, **values}}


def _server_env(values: dict[str, object], **options: str) -> list[dict[str, Any]]:
    env: list[dict[str, Any]] = _container(_pod(render(values, **options)), "server")["env"]
    return env


def _telemetry_env(values: dict[str, object]) -> dict[str, Any]:
    return _env(_container(_pod(render(values)), "server"))


def test_no_telemetry_by_default() -> None:
    names = [e["name"] for e in _server_env({})]
    assert not [name for name in names if name.startswith(("OTEL_", "CLAUDE_CODE_"))]
    assert "KLAUDE_POD_NAME" not in names


def test_telemetry_renders_exactly_this_environment() -> None:
    env = _server_env(_telemetry(), release="demo", namespace="agents")
    assert env[6:] == [
        {"name": "KLAUDE_POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "CLAUDE_CODE_ENABLE_TELEMETRY", "value": "1"},
        {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": COLLECTOR},
        {"name": "OTEL_EXPORTER_OTLP_PROTOCOL", "value": "http/protobuf"},
        {"name": "OTEL_METRICS_EXPORTER", "value": "otlp"},
        {"name": "OTEL_LOGS_EXPORTER", "value": "otlp"},
        {"name": "OTEL_LOG_USER_PROMPTS", "value": "0"},
        {"name": "OTEL_LOG_ASSISTANT_RESPONSES", "value": "0"},
        {"name": "OTEL_LOG_TOOL_DETAILS", "value": "0"},
        {"name": "OTEL_METRICS_INCLUDE_SESSION_ID", "value": "true"},
        {"name": "OTEL_METRICS_INCLUDE_ACCOUNT_UUID", "value": "false"},
        {
            "name": "OTEL_RESOURCE_ATTRIBUTES",
            "value": "service.name=klaude,k8s.namespace.name=agents,"
            "k8s.pod.name=$(KLAUDE_POD_NAME),klaude.release=demo",
        },
    ]


def test_telemetry_signals_protocol_and_content() -> None:
    values = _telemetry(
        otlp={"protocol": "grpc"},
        metrics=False,
        logs=False,
        traces=True,
        acceptContent=True,
        content={"prompts": True, "responses": True, "toolDetails": True},
    )
    env = _telemetry_env(values)
    assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "grpc"
    assert env["OTEL_METRICS_EXPORTER"] == "none"
    assert env["OTEL_LOGS_EXPORTER"] == "none"
    assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
    assert env["OTEL_TRACES_EXPORTER"] == "otlp"
    for name in ("OTEL_LOG_USER_PROMPTS", "OTEL_LOG_ASSISTANT_RESPONSES", "OTEL_LOG_TOOL_DETAILS"):
        assert env[name] == "1"


def test_telemetry_content_switches_one_by_one() -> None:
    values = _telemetry(acceptContent=True, content={"toolDetails": True})
    env = _telemetry_env(values)
    assert env["OTEL_LOG_USER_PROMPTS"] == "0"
    assert env["OTEL_LOG_ASSISTANT_RESPONSES"] == "0"
    assert env["OTEL_LOG_TOOL_DETAILS"] == "1"


def test_telemetry_headers_from_a_secret() -> None:
    env = _telemetry_env(_telemetry(otlp={"headersSecret": {"name": "otel", "key": "auth"}}))
    assert env["OTEL_EXPORTER_OTLP_HEADERS"] == {"secretKeyRef": {"name": "otel", "key": "auth"}}
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in _telemetry_env(_telemetry())


def test_telemetry_resource_attributes_follow_klaudes_own() -> None:
    values = _telemetry(resourceAttributes={"team": "platform", "deployment.environment": "prod"})
    attributes = _telemetry_env(values)["OTEL_RESOURCE_ATTRIBUTES"].split(",")
    assert attributes[4:] == ["deployment.environment=prod", "team=platform"]
    assert attributes[0] == "service.name=klaude"


def test_the_pod_name_is_defined_before_the_attributes_that_expand_it() -> None:
    names = [e["name"] for e in _server_env(_telemetry())]
    assert names.index("KLAUDE_POD_NAME") < names.index("OTEL_RESOURCE_ATTRIBUTES")


def test_telemetry_goes_to_the_server_alone() -> None:
    pod = _pod(render(_telemetry()))
    for container in pod["initContainers"]:
        assert "OTEL_" not in json.dumps(container)


def test_extra_env_may_configure_opentelemetry_while_telemetry_is_off() -> None:
    extra = {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": "http://elsewhere:4318"}
    assert _server_env({"server": {"extraEnv": [extra]}})[-1] == extra


# -- Usage telemetry for Prometheus (telemetry.export: prometheus, the collector sidecar) ---------


SCRAPER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}}}


def _prometheus(**values: object) -> dict[str, object]:
    return {"telemetry": {"enabled": True, "export": "prometheus", "logs": False, **values}}


def _collector_config(values: dict[str, object]) -> dict[str, Any]:
    (config_map,) = by_kind(render(values), "ConfigMap")
    assert config_map["metadata"]["name"] == "t-klaude-telemetry"
    config: dict[str, Any] = yaml.safe_load(config_map["data"]["config.yaml"])
    return config


@pytest.mark.parametrize("values", [{}, _telemetry()], ids=["default", "otlp"])
def test_no_collector_unless_prometheus_mode(values: dict[str, object]) -> None:
    docs = render(values)
    assert not by_kind(docs, "ConfigMap")
    pod = _pod(docs)
    assert [c["name"] for c in pod["initContainers"]] == ["volumes", "install", "api"]
    assert "telemetry-config" not in {v["name"] for v in pod["volumes"]}


def test_the_collector_sidecar() -> None:
    pod = _pod(render(_prometheus()))
    # First: it listens before any server starts, and its memory limit is the smallest.
    assert [c["name"] for c in pod["initContainers"]] == ["telemetry", "volumes", "install", "api"]
    image = CHART_VALUES["telemetry"]["collector"]["image"]
    assert _container(pod, "telemetry") == {
        "name": "telemetry",
        "image": f"otel/opentelemetry-collector-contrib:{image['tag']}@{image['digest']}",
        "imagePullPolicy": "IfNotPresent",
        "restartPolicy": "Always",
        "args": ["--config=/etc/klaude-telemetry/config.yaml"],
        "ports": [{"name": "telemetry", "containerPort": 9464, "protocol": "TCP"}],
        "volumeMounts": [{"name": "telemetry-config", "mountPath": "/etc/klaude-telemetry", "readOnly": True}],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": {"requests": {"cpu": "50m", "memory": "256Mi"}, "limits": {"memory": "256Mi"}},
    }
    assert {v["name"]: v for v in pod["volumes"]}["telemetry-config"] == {
        "name": "telemetry-config",
        "configMap": {"name": "t-klaude-telemetry"},
    }


def test_the_collector_keeps_the_memory_limits_from_stepping_down() -> None:
    pod = _pod(render(_prometheus()))
    limits = [c["resources"]["limits"]["memory"] for c in pod["initContainers"] + pod["containers"]]
    assert limits == ["256Mi", "256Mi", "256Mi", "1Gi", "4Gi"]


def test_the_collector_image_is_pinned_by_tag_and_digest() -> None:
    image = CHART_VALUES["telemetry"]["collector"]["image"]
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", image["tag"])
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image["digest"])


def test_the_collector_takes_otlp_on_loopback_and_serves_prometheus() -> None:
    config = _collector_config(_prometheus())
    assert config["receivers"] == {"otlp": {"protocols": {"http": {"endpoint": "127.0.0.1:4318"}}}}
    assert config["exporters"] == {"prometheus": {"endpoint": ":9464", "resource_constant_labels": {"included": ["*"]}}}
    # Its own metrics are off: nothing else of it listens.
    assert config["service"]["telemetry"] == {"metrics": {"level": "none"}}
    assert config["service"]["pipelines"] == {
        "metrics": {
            "receivers": ["otlp"],
            "processors": ["filter/claude-code", "transform/identity"],
            "exporters": ["prometheus"],
        }
    }
    assert _collector_config(_prometheus(prometheus={"port": 9500}))["exporters"]["prometheus"]["endpoint"] == ":9500"


def test_the_collector_keeps_only_claude_codes_metrics() -> None:
    assert _collector_config(_prometheus())["processors"]["filter/claude-code"] == {
        "error_mode": "propagate",
        "metrics": {"metric": [r'not IsMatch(metric.name, "^claude_code\\.")']},
    }


def test_the_collector_deletes_the_accounts_identity_everywhere() -> None:
    transform = _collector_config(_prometheus())["processors"]["transform/identity"]
    assert transform["error_mode"] == "propagate"
    assert transform["metric_statements"] == [
        {
            "context": context,
            "statements": [
                rf'delete_matching_keys({context}.attributes, "^(user|enduser)\\.")',
                f'delete_key({context}.attributes, "organization.id")',
            ],
        }
        for context in ("resource", "scope", "datapoint")
    ]


def test_a_new_collector_configuration_rolls_the_pod() -> None:
    def checksum(values: dict[str, object]) -> str:
        docs = render(values)
        (config_map,) = by_kind(docs, "ConfigMap")
        (deployment,) = by_kind(docs, "Deployment")
        found: str = deployment["spec"]["template"]["metadata"]["annotations"]["checksum/telemetry"]
        assert found == hashlib.sha256(config_map["data"]["config.yaml"].rstrip("\n").encode()).hexdigest()
        return found

    assert checksum(_prometheus()) != checksum(_prometheus(prometheus={"port": 9500}))


def test_prometheus_mode_sends_the_collector_metrics_alone() -> None:
    env = _server_env(_prometheus(), release="demo", namespace="agents")
    assert env[6:] == [
        {"name": "KLAUDE_POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "CLAUDE_CODE_ENABLE_TELEMETRY", "value": "1"},
        {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": "http://127.0.0.1:4318"},
        {"name": "OTEL_EXPORTER_OTLP_PROTOCOL", "value": "http/protobuf"},
        {"name": "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "value": "cumulative"},
        {"name": "OTEL_METRICS_EXPORTER", "value": "otlp"},
        {"name": "OTEL_LOGS_EXPORTER", "value": "none"},
        {"name": "OTEL_TRACES_EXPORTER", "value": "none"},
        {"name": "OTEL_LOG_USER_PROMPTS", "value": "0"},
        {"name": "OTEL_LOG_ASSISTANT_RESPONSES", "value": "0"},
        {"name": "OTEL_LOG_TOOL_DETAILS", "value": "0"},
        {"name": "OTEL_METRICS_INCLUDE_SESSION_ID", "value": "true"},
        {"name": "OTEL_METRICS_INCLUDE_ACCOUNT_UUID", "value": "false"},
        {
            "name": "OTEL_RESOURCE_ATTRIBUTES",
            "value": "service.name=klaude,k8s.namespace.name=agents,"
            "k8s.pod.name=$(KLAUDE_POD_NAME),klaude.release=demo",
        },
    ]


def test_the_temporality_is_the_charts_only_in_prometheus_mode() -> None:
    extra = {"server": {"extraEnv": [{"name": "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "value": "delta"}]}}
    error = render_error({**extra, **_prometheus()})
    assert "server.extraEnv must not set OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE" in error
    render({**extra, **_telemetry()})


def test_the_scrape_port_is_admitted_from_the_metrics_peers_alone() -> None:
    proxy = {"podSelector": {"matchLabels": {"app": "proxy"}}}
    values = {**_prometheus(), "networkPolicy": {"apiFrom": [proxy], "metricsFrom": [SCRAPER]}}
    (policy,) = by_kind(render(values), "NetworkPolicy")
    assert policy["spec"]["ingress"] == [
        {"from": [proxy], "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [SCRAPER], "ports": [{"protocol": "TCP", "port": 9090}, {"protocol": "TCP", "port": 9464}]},
    ]
    (policy,) = by_kind(render({**_prometheus(), "networkPolicy": {"apiFrom": [proxy]}}), "NetworkPolicy")
    assert policy["spec"]["ingress"] == [{"from": [proxy], "ports": [{"protocol": "TCP", "port": 8080}]}]


def test_the_pod_monitor_scrapes_the_collector_too() -> None:
    values = {**_prometheus(), "metrics": {"podMonitor": {"enabled": True, "interval": "30s"}}}
    (monitor,) = by_kind(render(values), "PodMonitor")
    assert monitor["spec"]["podMetricsEndpoints"] == [
        {"port": "metrics", "path": "/metrics", "interval": "30s"},
        {"port": "telemetry", "path": "/metrics", "interval": "30s"},
    ]


def test_the_service_carries_the_api_alone_in_prometheus_mode() -> None:
    (service,) = by_kind(render(_prometheus()), "Service")
    assert [p["name"] for p in service["spec"]["ports"]] == ["http"]


@pytest.mark.parametrize("key", ["api", "metrics"])
def test_refuses_a_scrape_port_another_listener_has(key: str) -> None:
    port = 8080 if key == "api" else 9090
    error = render_error(_prometheus(prometheus={"port": port}))
    assert f"telemetry.prometheus.port ({port}) must differ from api.port and metrics.port" in error


def test_a_scrape_port_of_another_listener_is_no_matter_in_otlp_mode() -> None:
    render(_telemetry(prometheus={"port": 9090}))


# -- NOTES.txt -----------------------------------------------------------------------------------


def test_the_notes_name_each_repository_only_when_there_are_some() -> None:
    urls = ["https://github.com/example/app.git", "https://github.com/example/docs.git"]
    text = notes({"repositories": [{"url": urls[0]}, {"url": urls[1], "name": "handbook"}]})
    assert re.findall(r"^  (\S+): sessions start in claude\.ai/code", text, re.M) == ["app", "handbook"]
    assert "sessions start in" not in notes()


def test_the_notes_warn_of_docker_only_when_it_is_on() -> None:
    assert "docker" not in notes().lower()
    on_the_node = notes(_docker(storage={"size": "5Gi"}))
    assert "Docker is on: a privileged container runs in this pod" in on_the_node
    assert "emptyDir of at most 5Gi" in on_the_node
    on_a_volume = notes(_docker(storage={"kind": "ephemeral"}))
    assert "Docker is on: a privileged container runs in this pod" in on_a_volume
    assert "emptyDir" not in on_a_volume


def test_the_notes_keep_the_sign_in() -> None:
    assert "kubectl exec -it deploy/t-klaude -n default -c server -- claude auth login" in notes()
    assert "WARNING: signing in also turns on Remote Control" in notes({"api": {"signIn": {"enabled": True}}})
