"""Startup validation of the authentication settings."""

import pytest

from app.core.ingest_keys import PepperConfigError
from app.core.settings import (
    AuthSettings,
    PasswordSettings,
    SettingsError,
    load_auth_settings,
    load_password_settings,
    normalize_host,
    normalize_origin,
)
from app.main import create_app

ORIGINS = "NOINXTRACE_ALLOWED_ORIGINS"
PEPPER = "NOINXTRACE_INGEST_KEY_PEPPER"
GOOD_PEPPER = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://dashboard.test", "https://dashboard.test"),
        ("HTTPS://Dashboard.TEST", "https://dashboard.test"),
        ("https://dashboard.test:443", "https://dashboard.test"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("http://127.0.0.1:80", "http://127.0.0.1"),
        ("http://[::1]:3000", "http://[::1]:3000"),
        ("https://dashboard.test:8443", "https://dashboard.test:8443"),
    ],
)
def test_origin_normalization(value, expected):
    assert normalize_origin(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "null",
        "*",
        "https://*.dashboard.test",
        "https://dashboard.test/",
        "https://dashboard.test/path",
        "https://dashboard.test?x=1",
        "https://dashboard.test#frag",
        "https://user:pw@dashboard.test",
        "ftp://dashboard.test",
        "dashboard.test",
        "https:dashboard.test",
        "https://dashboard.test:99999",
        "https://dashboard.test:abc",
        "https://dash board.test",
        "https://dashboard.test\r\nX: y",
        "https://dashboard.tést",
        "x" * 300,
    ],
)
def test_origin_rejects_non_origins(value):
    assert normalize_origin(value) is None


def test_defaults_are_strict_and_short_lived():
    settings = load_auth_settings({ORIGINS: "https://dashboard.test"})
    assert settings.cookie_secure is True
    assert settings.session_cookie_name == "__Host-noinxtrace_session"
    assert settings.session_idle_seconds == 1800
    assert settings.session_absolute_seconds == 28800
    assert settings.login_max_failures == 5
    assert settings.passwords.memory_kib >= 19456
    assert settings.passwords.time_cost >= 2


def test_insecure_cookie_is_allowed_only_for_loopback_origins():
    local = load_auth_settings(
        {ORIGINS: "http://localhost:3000", "NOINXTRACE_COOKIE_SECURE": "false"}
    )
    assert local.cookie_secure is False
    assert local.session_cookie_name == "noinxtrace_session"
    with pytest.raises(SettingsError, match="loopback"):
        load_auth_settings(
            {ORIGINS: "https://dashboard.test", "NOINXTRACE_COOKIE_SECURE": "false"}
        )
    with pytest.raises(SettingsError, match="loopback"):
        load_auth_settings(
            {
                ORIGINS: "http://localhost:3000,https://dashboard.test",
                "NOINXTRACE_COOKIE_SECURE": "false",
            }
        )


def test_remote_http_origin_is_refused():
    with pytest.raises(SettingsError, match="https"):
        load_auth_settings({ORIGINS: "http://dashboard.test"})
    assert load_auth_settings({ORIGINS: "http://127.0.0.1:3000"})


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {ORIGINS: ""},
        {ORIGINS: " , "},
        {ORIGINS: "*"},
        {ORIGINS: "https://dashboard.test/path"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_COOKIE_SECURE": "0"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_COOKIE_SECURE": "FALSE"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_SESSION_IDLE_SECONDS": "5"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_SESSION_IDLE_SECONDS": "x"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_SESSION_IDLE_SECONDS": "-1"},
        {
            ORIGINS: "https://dashboard.test",
            "NOINXTRACE_SESSION_IDLE_SECONDS": "7200",
            "NOINXTRACE_SESSION_ABSOLUTE_SECONDS": "3600",
        },
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_LOGIN_MAX_FAILURES": "0"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_LOGIN_LOCKOUT_SECONDS": "1"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_ARGON2_MEMORY_KIB": "1024"},
        {ORIGINS: "https://dashboard.test", "NOINXTRACE_ARGON2_TIME_COST": "1"},
    ],
)
def test_invalid_settings_stop_startup(environ):
    with pytest.raises(SettingsError):
        load_auth_settings(environ)


def test_errors_never_echo_values():
    secret_looking = "https://user:topsecretvalue@dashboard.test"
    with pytest.raises(SettingsError) as raised:
        load_auth_settings({ORIGINS: secret_looking})
    assert "topsecretvalue" not in str(raised.value)


def test_weaker_than_the_password_baseline_is_refused():
    with pytest.raises(SettingsError):
        PasswordSettings(memory_kib=8192)
    with pytest.raises(SettingsError):
        PasswordSettings(time_cost=1)
    assert load_password_settings({}).memory_kib == 19456
    with pytest.raises(SettingsError):
        AuthSettings(allowed_origins=frozenset())


def test_create_app_fails_fast_on_bad_configuration(monkeypatch):
    for name in (ORIGINS, PEPPER, "NOINXTRACE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SettingsError):
        create_app()
    monkeypatch.setenv(ORIGINS, "https://dashboard.test")
    with pytest.raises(PepperConfigError):
        create_app()
    monkeypatch.setenv(PEPPER, "short")
    with pytest.raises(PepperConfigError) as raised:
        create_app()
    assert "short" not in str(raised.value)
    monkeypatch.setenv(PEPPER, GOOD_PEPPER)
    with pytest.raises(RuntimeError, match="NOINXTRACE_DATABASE_URL"):
        create_app()


HOSTS = "NOINXTRACE_ALLOWED_HOSTS"


def test_allowed_hosts_default_to_the_origin_hosts():
    settings = load_auth_settings(
        {ORIGINS: "https://dashboard.test:8443,http://localhost:3000"}
    )
    assert settings.allowed_hosts == frozenset()
    assert settings.trusted_hosts == {"dashboard.test", "localhost"}


def test_explicit_allowed_hosts_replace_the_default():
    settings = load_auth_settings(
        {
            ORIGINS: "https://dashboard.test",
            HOSTS: " API.Dashboard.test , 127.0.0.1,::1,,",
        }
    )
    assert settings.trusted_hosts == {"api.dashboard.test", "127.0.0.1", "::1"}


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "*.dashboard.test",
        "https://dashboard.test",
        "dashboard.test:8443",
        "dashboard.test/path",
        "dash board.test",
        "dashboard..test",
        "-dashboard.test",
        "dashboard.test.",
        "dashboard.tést",
        "[::1]",
        "x" * 300,
    ],
)
def test_invalid_allowed_hosts_stop_startup_without_echo(value):
    with pytest.raises(SettingsError) as raised:
        load_auth_settings({ORIGINS: "https://dashboard.test", HOSTS: value})
    assert value not in str(raised.value)
    assert HOSTS in str(raised.value)


def test_direct_construction_validates_hosts():
    with pytest.raises(SettingsError):
        AuthSettings(
            allowed_origins=frozenset({"https://dashboard.test"}),
            allowed_hosts=frozenset({"*"}),
        )
    assert normalize_host("Dashboard.TEST") == "dashboard.test"
    assert normalize_host(None) is None
