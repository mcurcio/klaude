"""Settings.from_env reads the server's environment and refuses a bad one by name."""

from __future__ import annotations

import ipaddress
from pathlib import Path

import pytest

from klaude_api import (
    ENV_ALLOWED_HOSTS,
    ENV_CLAUDE_BIN,
    ENV_CLAUDE_CONFIG_DIR,
    ENV_CLAUDE_HOME,
    ENV_METRICS_PORT,
    ENV_POD_IPS,
    ENV_PORT,
    ENV_READY_SCRIPT,
    ENV_REPOSITORY_STATUS_DIR,
    ENV_SETUP_SIGNAL_DIR,
    ENV_SIGN_IN,
    ENV_SIGN_IN_EMAIL,
)
from klaude_api.settings import Settings, SettingsError, SignInSettings
from klaude_api.web import HostAllowlist

GOOD = {
    ENV_PORT: "8080",
    ENV_METRICS_PORT: "9090",
    ENV_READY_SCRIPT: "/usr/local/bin/klaude-ready",
    ENV_CLAUDE_HOME: "/home/claude",
    ENV_CLAUDE_CONFIG_DIR: "/home/claude/.claude",
}
SIGN_IN = {**GOOD, ENV_SIGN_IN: "true", ENV_CLAUDE_BIN: "/opt/klaude/claude/bin/claude"}


def test_settings_from_env_with_sign_in_off() -> None:
    settings = Settings.from_env({**GOOD, "HOME": "/elsewhere"})
    assert settings == Settings(
        port=8080,
        metrics_port=9090,
        ready_script=Path("/usr/local/bin/klaude-ready"),
        claude_home=Path("/home/claude"),
        claude_config_dir=Path("/home/claude/.claude"),
        sign_in=None,
        allowed_hosts=HostAllowlist(),
        repository_status_dir=None,
        setup_signal_dir=None,
    )


def test_the_repository_status_directory_is_optional() -> None:
    assert Settings.from_env({**GOOD, ENV_REPOSITORY_STATUS_DIR: ""}).repository_status_dir is None
    settings = Settings.from_env({**GOOD, ENV_REPOSITORY_STATUS_DIR: "/run/klaude/status"})
    assert settings.repository_status_dir == Path("/run/klaude/status")


def test_the_setup_signal_directory_is_optional() -> None:
    assert Settings.from_env({**GOOD, ENV_SETUP_SIGNAL_DIR: ""}).setup_signal_dir is None
    settings = Settings.from_env({**GOOD, ENV_SETUP_SIGNAL_DIR: "/run/klaude-setup"})
    assert settings.setup_signal_dir == Path("/run/klaude-setup")


def test_allowed_hosts_are_the_pod_ips_and_the_listed_hosts() -> None:
    environ = {**GOOD, ENV_POD_IPS: "10.244.0.7,fd00::7", ENV_ALLOWED_HOSTS: "klaude,klaude.ns.svc,Api.Example.Test"}
    assert Settings.from_env(environ).allowed_hosts == HostAllowlist(
        frozenset({"klaude", "klaude.ns.svc", "api.example.test"}),
        frozenset({ipaddress.ip_address("10.244.0.7"), ipaddress.ip_address("fd00::7")}),
    )


def test_empty_host_lists_are_none() -> None:
    assert Settings.from_env({**GOOD, ENV_POD_IPS: "", ENV_ALLOWED_HOSTS: ""}).allowed_hosts == HostAllowlist()


def test_sign_in_false_is_off() -> None:
    assert Settings.from_env({**GOOD, ENV_SIGN_IN: "false"}).sign_in is None


def test_sign_in_off_never_reads_the_binary() -> None:
    assert Settings.from_env({**GOOD, ENV_CLAUDE_BIN: "relative"}).sign_in is None


def test_sign_in_true_carries_the_binary() -> None:
    settings = Settings.from_env(SIGN_IN)
    assert settings.sign_in == SignInSettings(claude_bin=Path("/opt/klaude/claude/bin/claude"))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (ENV_PORT, ""),
        (ENV_PORT, "+80"),
        (ENV_PORT, " 80"),
        (ENV_PORT, "0"),
        (ENV_PORT, "70000"),
        (ENV_METRICS_PORT, "nine"),
        (ENV_METRICS_PORT, "65536"),
        (ENV_READY_SCRIPT, "./ready.sh"),
        (ENV_CLAUDE_HOME, "home/claude"),
        (ENV_CLAUDE_CONFIG_DIR, "home/claude/.claude"),
        (ENV_REPOSITORY_STATUS_DIR, "run/klaude/status"),
        (ENV_SETUP_SIGNAL_DIR, "run/klaude-setup"),
        (ENV_SIGN_IN, "yes"),
        (ENV_SIGN_IN, "True"),
        (ENV_SIGN_IN, ""),
        (ENV_POD_IPS, "klaude.ns.svc"),
        (ENV_POD_IPS, "10.244.0.7,"),
        (ENV_POD_IPS, "10.244.0.7:8080"),
        (ENV_ALLOWED_HOSTS, "klaude.ns.svc:80"),
        (ENV_ALLOWED_HOSTS, "a,,b"),
        (ENV_ALLOWED_HOSTS, "*.example.test"),
        (ENV_ALLOWED_HOSTS, "klaude ns"),
    ],
)
def test_a_bad_setting_names_the_variable_not_the_value(name: str, value: str) -> None:
    with pytest.raises(SettingsError) as raised:
        Settings.from_env({**GOOD, name: value})
    assert name in str(raised.value)
    if len(value) > 2:
        assert value not in str(raised.value)


@pytest.mark.parametrize("name", [ENV_PORT, ENV_METRICS_PORT, ENV_READY_SCRIPT, ENV_CLAUDE_HOME, ENV_CLAUDE_CONFIG_DIR])
def test_a_missing_setting_is_an_error(name: str) -> None:
    environ = {k: v for k, v in GOOD.items() if k != name}
    with pytest.raises(SettingsError, match=name):
        Settings.from_env(environ)


def test_equal_ports_are_refused() -> None:
    with pytest.raises(SettingsError, match=ENV_METRICS_PORT):
        Settings.from_env({**GOOD, ENV_METRICS_PORT: GOOD[ENV_PORT]})


# The shapes the API takes and refuses; tests/chart/test_schema.py holds the chart's schema to the same lists.
EMAILS = ["someone@example.com", "some.one+tag@mail.example.com", "o'brien@example.com", "a@b"]
NOT_EMAILS = [
    "someone",
    "@example.com",
    "someone@",
    "-someone@example.com",
    "--help@example.com",
    " someone@example.com",
    "someone@example.com ",
    "someone@example.com\n",
    "some\tone@example.com",
    "some\x00one@example.com",
    "some\x7fone@example.com",
    "someone@example.com,other@example.com",
    "someone@example.com other@example.com",
    "someone@other@example.com",
    "Someone <someone@example.com>",
    "someone@-example.com",
    "someone@example..com",
    "söme@example.com",
    "a" * 250 + "@b.cd",
]


@pytest.mark.parametrize("email", EMAILS)
def test_sign_in_carries_the_email_out_of_its_repr(email: str) -> None:
    settings = Settings.from_env({**SIGN_IN, ENV_SIGN_IN_EMAIL: email})
    assert settings.sign_in is not None
    assert settings.sign_in.email == email
    assert email not in repr(settings)


def test_an_empty_email_is_none() -> None:
    settings = Settings.from_env({**SIGN_IN, ENV_SIGN_IN_EMAIL: ""})
    assert settings.sign_in is not None
    assert settings.sign_in.email is None


@pytest.mark.parametrize("email", NOT_EMAILS)
def test_a_bad_email_names_the_variable_not_the_value(email: str) -> None:
    with pytest.raises(SettingsError, match=ENV_SIGN_IN_EMAIL) as raised:
        Settings.from_env({**SIGN_IN, ENV_SIGN_IN_EMAIL: email})
    assert email not in str(raised.value)


def test_sign_in_off_never_reads_the_email() -> None:
    assert Settings.from_env({**GOOD, ENV_SIGN_IN_EMAIL: "not an address"}).sign_in is None


def test_sign_in_true_needs_the_binary() -> None:
    environ = {k: v for k, v in SIGN_IN.items() if k != ENV_CLAUDE_BIN}
    with pytest.raises(SettingsError, match=ENV_CLAUDE_BIN):
        Settings.from_env(environ)


def test_sign_in_true_needs_an_absolute_binary() -> None:
    with pytest.raises(SettingsError, match=ENV_CLAUDE_BIN):
        Settings.from_env({**SIGN_IN, ENV_CLAUDE_BIN: "bin/claude"})
