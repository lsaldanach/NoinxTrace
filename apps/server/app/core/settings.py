"""Server-owned authentication and ingest settings. Invalid values stop startup.

Every value comes from the environment. Error messages name the variable and
never echo its value.
"""

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

ALLOWED_ORIGINS_ENV = "NOINXTRACE_ALLOWED_ORIGINS"
ALLOWED_HOSTS_ENV = "NOINXTRACE_ALLOWED_HOSTS"
COOKIE_SECURE_ENV = "NOINXTRACE_COOKIE_SECURE"
SESSION_IDLE_ENV = "NOINXTRACE_SESSION_IDLE_SECONDS"
SESSION_ABSOLUTE_ENV = "NOINXTRACE_SESSION_ABSOLUTE_SECONDS"
SESSION_MAX_ACTIVE_ENV = "NOINXTRACE_SESSION_MAX_ACTIVE"
LOGIN_MAX_FAILURES_ENV = "NOINXTRACE_LOGIN_MAX_FAILURES"
LOGIN_MAX_FAILURES_ADDRESS_ENV = "NOINXTRACE_LOGIN_MAX_FAILURES_PER_ADDRESS"
LOGIN_WINDOW_ENV = "NOINXTRACE_LOGIN_WINDOW_SECONDS"
LOGIN_LOCKOUT_ENV = "NOINXTRACE_LOGIN_LOCKOUT_SECONDS"
INGEST_BURST_ENV = "NOINXTRACE_INGEST_BURST"
INGEST_PER_MINUTE_ENV = "NOINXTRACE_INGEST_REQUESTS_PER_MINUTE"
INGEST_KEY_BURST_ENV = "NOINXTRACE_INGEST_KEY_BURST"
INGEST_KEY_PER_MINUTE_ENV = "NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE"
INGEST_BODY_TIMEOUT_ENV = "NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS"
INGEST_MAX_IN_FLIGHT_ENV = "NOINXTRACE_INGEST_MAX_IN_FLIGHT"
SEARCH_CONCURRENCY_ENV = "NOINXTRACE_SEARCH_MAX_CONCURRENT_PER_PROJECT"
EVALUATION_AUTOSTART_ENV = "NOINXTRACE_EVALUATION_AUTOSTART"
ARGON2_MEMORY_ENV = "NOINXTRACE_ARGON2_MEMORY_KIB"
ARGON2_TIME_ENV = "NOINXTRACE_ARGON2_TIME_COST"
ARGON2_PARALLELISM_ENV = "NOINXTRACE_ARGON2_PARALLELISM"
ARGON2_CONCURRENCY_ENV = "NOINXTRACE_ARGON2_CONCURRENCY"

# OWASP Password Storage Cheat Sheet floor for Argon2id: 19 MiB, 2 iterations, 1 lane.
MIN_ARGON2_MEMORY_KIB = 19456
MAX_ARGON2_MEMORY_KIB = 1048576
MIN_ARGON2_TIME_COST = 2
MAX_ARGON2_TIME_COST = 10
MAX_ARGON2_PARALLELISM = 16
MAX_ARGON2_CONCURRENCY = 64

_DEFAULT_PORTS = {"http": 80, "https": 443}


class SettingsError(RuntimeError):
    """A setting is missing or unsafe. Stop startup."""


def is_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_origin(value: object) -> str | None:
    """Return ``scheme://host[:port]`` in canonical form, or None if not an origin.

    Accepts only an HTTP or HTTPS origin with no userinfo, path, query or
    fragment, so a wildcard, ``null`` and a full URL are all rejected.
    """
    if not isinstance(value, str) or not value or len(value) > 255:
        return None
    if not value.isascii() or any(ch in value for ch in " \t\r\n*"):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment or value.endswith(("?", "#")):
        return None
    if f"{parts.scheme}://" not in value.lower():
        return None
    rendered = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        rendered = f"{rendered}:{port}"
    return f"{parts.scheme}://{rendered}"


def origin_host(origin: str) -> str:
    host = urlsplit(origin).hostname
    assert host is not None
    return host


_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_host(value: object) -> str | None:
    """Return a lowercase host name or IP literal, or None if it is not one.

    A host has no scheme, port, path, wildcard, whitespace or non-ASCII byte.
    IPv6 literals are written without brackets.
    """
    if not isinstance(value, str) or not value or len(value) > 253:
        return None
    if not value.isascii():
        return None
    host = value.lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    labels = host.split(".")
    if all(_HOST_LABEL.fullmatch(label) for label in labels):
        return host
    return None


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise SettingsError(f"{name} must be between {low} and {high}")


@dataclass(frozen=True, slots=True)
class PasswordSettings:
    """Argon2id cost parameters. Never weaker than the OWASP baseline."""

    memory_kib: int = MIN_ARGON2_MEMORY_KIB
    time_cost: int = MIN_ARGON2_TIME_COST
    parallelism: int = 1
    concurrency: int = 4

    def __post_init__(self) -> None:
        _check_range(
            ARGON2_MEMORY_ENV,
            self.memory_kib,
            MIN_ARGON2_MEMORY_KIB,
            MAX_ARGON2_MEMORY_KIB,
        )
        _check_range(
            ARGON2_TIME_ENV, self.time_cost, MIN_ARGON2_TIME_COST, MAX_ARGON2_TIME_COST
        )
        _check_range(
            ARGON2_PARALLELISM_ENV, self.parallelism, 1, MAX_ARGON2_PARALLELISM
        )
        _check_range(
            ARGON2_CONCURRENCY_ENV, self.concurrency, 1, MAX_ARGON2_CONCURRENCY
        )


@dataclass(frozen=True, slots=True)
class IngestQuotaSettings:
    burst: int = 20
    per_minute: int = 60
    key_burst: int = 10
    key_per_minute: int = 30

    def __post_init__(self) -> None:
        _check_range(INGEST_BURST_ENV, self.burst, 1, 1000)
        _check_range(INGEST_PER_MINUTE_ENV, self.per_minute, 1, 60_000)
        _check_range(INGEST_KEY_BURST_ENV, self.key_burst, 1, 1000)
        _check_range(INGEST_KEY_PER_MINUTE_ENV, self.key_per_minute, 1, 60_000)


@dataclass(frozen=True, slots=True)
class IngestLimitsSettings:
    body_timeout_seconds: int = 10
    max_in_flight: int = 32

    def __post_init__(self) -> None:
        _check_range(INGEST_BODY_TIMEOUT_ENV, self.body_timeout_seconds, 1, 300)
        _check_range(INGEST_MAX_IN_FLIGHT_ENV, self.max_in_flight, 1, 1024)


@dataclass(frozen=True, slots=True)
class ReadLimitsSettings:
    """Concurrent expensive reads one project may have in flight."""

    search_per_project: int = 2

    def __post_init__(self) -> None:
        _check_range(SEARCH_CONCURRENCY_ENV, self.search_per_project, 1, 32)


@dataclass(frozen=True, slots=True)
class AuthSettings:
    allowed_origins: frozenset[str]
    evaluation_autostart: bool = True
    allowed_hosts: frozenset[str] = frozenset()
    cookie_secure: bool = True
    session_idle_seconds: int = 1800
    session_absolute_seconds: int = 28800
    session_max_active: int = 10
    login_max_failures: int = 5
    login_max_failures_per_address: int = 20
    login_window_seconds: int = 900
    login_lockout_seconds: int = 900
    passwords: PasswordSettings = PasswordSettings()
    ingest_quota: IngestQuotaSettings = IngestQuotaSettings()
    ingest_limits: IngestLimitsSettings = IngestLimitsSettings()
    read_limits: ReadLimitsSettings = ReadLimitsSettings()
    otlp_enabled: bool = False

    def __post_init__(self) -> None:
        if not self.allowed_origins:
            raise SettingsError(f"Set {ALLOWED_ORIGINS_ENV}")
        for origin in self.allowed_origins:
            if normalize_origin(origin) != origin:
                raise SettingsError(f"{ALLOWED_ORIGINS_ENV} holds an invalid origin")
            if origin.startswith("http://") and not is_loopback_host(
                origin_host(origin)
            ):
                raise SettingsError(
                    f"{ALLOWED_ORIGINS_ENV} requires https outside loopback hosts"
                )
        for host in self.allowed_hosts:
            if normalize_host(host) != host:
                raise SettingsError(f"{ALLOWED_HOSTS_ENV} holds an invalid host")
        if not self.cookie_secure and not all(
            is_loopback_host(origin_host(origin)) for origin in self.allowed_origins
        ):
            raise SettingsError(
                f"{COOKIE_SECURE_ENV}=false is allowed only when every allowed "
                "origin is a loopback host"
            )
        _check_range(SESSION_IDLE_ENV, self.session_idle_seconds, 60, 86400)
        _check_range(SESSION_ABSOLUTE_ENV, self.session_absolute_seconds, 300, 604800)
        if self.session_absolute_seconds < self.session_idle_seconds:
            raise SettingsError(
                f"{SESSION_ABSOLUTE_ENV} must not be shorter than {SESSION_IDLE_ENV}"
            )
        _check_range(SESSION_MAX_ACTIVE_ENV, self.session_max_active, 1, 100)
        _check_range(LOGIN_MAX_FAILURES_ENV, self.login_max_failures, 1, 100)
        _check_range(
            LOGIN_MAX_FAILURES_ADDRESS_ENV, self.login_max_failures_per_address, 1, 1000
        )
        _check_range(LOGIN_WINDOW_ENV, self.login_window_seconds, 60, 86400)
        _check_range(LOGIN_LOCKOUT_ENV, self.login_lockout_seconds, 60, 86400)

    @property
    def trusted_hosts(self) -> frozenset[str]:
        """Hosts the server answers to: the explicit list, else the origins' hosts."""
        if self.allowed_hosts:
            return self.allowed_hosts
        return frozenset(origin_host(origin) for origin in self.allowed_origins)

    @property
    def session_cookie_name(self) -> str:
        # The __Host- prefix makes browsers refuse a cookie that sets Domain, or
        # that is set over HTTP or from a sibling host.
        return (
            "__Host-noinxtrace_session" if self.cookie_secure else "noinxtrace_session"
        )

    @property
    def device_cookie_name(self) -> str:
        return "__Host-noinxtrace_device" if self.cookie_secure else "noinxtrace_device"


def _read_int(environ: Mapping[str, str], name: str, default: int) -> int:
    value = environ.get(name)
    if value is None or value == "":
        return default
    if not (value.isascii() and value.isdigit()) or len(value) > 9:
        raise SettingsError(f"{name} must be a positive integer")
    return int(value)


def _read_bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    value = environ.get(name)
    if value is None or value == "":
        return default
    if value == "true":
        return True
    if value == "false":
        return False
    raise SettingsError(f"{name} must be true or false")


def load_auth_settings(environ: Mapping[str, str] | None = None) -> AuthSettings:
    """Read and validate the authentication settings. Call it once at startup."""
    environ = os.environ if environ is None else environ
    raw = environ.get(ALLOWED_ORIGINS_ENV, "")
    origins: set[str] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        origin = normalize_origin(item)
        if origin is None:
            raise SettingsError(f"{ALLOWED_ORIGINS_ENV} holds an invalid origin")
        origins.add(origin)
    if not origins:
        raise SettingsError(f"Set {ALLOWED_ORIGINS_ENV} to the dashboard origin")
    hosts: set[str] = set()
    for item in environ.get(ALLOWED_HOSTS_ENV, "").split(","):
        item = item.strip()
        if not item:
            continue
        host = normalize_host(item)
        if host is None:
            raise SettingsError(f"{ALLOWED_HOSTS_ENV} holds an invalid host")
        hosts.add(host)
    defaults = AuthSettings.__dataclass_fields__
    quota_defaults = IngestQuotaSettings()
    limit_defaults = IngestLimitsSettings()
    return AuthSettings(
        allowed_origins=frozenset(origins),
        allowed_hosts=frozenset(hosts),
        cookie_secure=_read_bool(environ, COOKIE_SECURE_ENV, True),
        evaluation_autostart=_read_bool(environ, EVALUATION_AUTOSTART_ENV, True),
        session_idle_seconds=_read_int(
            environ, SESSION_IDLE_ENV, defaults["session_idle_seconds"].default
        ),
        session_absolute_seconds=_read_int(
            environ, SESSION_ABSOLUTE_ENV, defaults["session_absolute_seconds"].default
        ),
        session_max_active=_read_int(
            environ, SESSION_MAX_ACTIVE_ENV, defaults["session_max_active"].default
        ),
        login_max_failures=_read_int(
            environ, LOGIN_MAX_FAILURES_ENV, defaults["login_max_failures"].default
        ),
        login_max_failures_per_address=_read_int(
            environ,
            LOGIN_MAX_FAILURES_ADDRESS_ENV,
            defaults["login_max_failures_per_address"].default,
        ),
        login_window_seconds=_read_int(
            environ, LOGIN_WINDOW_ENV, defaults["login_window_seconds"].default
        ),
        login_lockout_seconds=_read_int(
            environ, LOGIN_LOCKOUT_ENV, defaults["login_lockout_seconds"].default
        ),
        passwords=load_password_settings(environ),
        ingest_quota=IngestQuotaSettings(
            burst=_read_int(environ, INGEST_BURST_ENV, quota_defaults.burst),
            per_minute=_read_int(
                environ, INGEST_PER_MINUTE_ENV, quota_defaults.per_minute
            ),
            key_burst=_read_int(
                environ, INGEST_KEY_BURST_ENV, quota_defaults.key_burst
            ),
            key_per_minute=_read_int(
                environ, INGEST_KEY_PER_MINUTE_ENV, quota_defaults.key_per_minute
            ),
        ),
        ingest_limits=IngestLimitsSettings(
            body_timeout_seconds=_read_int(
                environ, INGEST_BODY_TIMEOUT_ENV, limit_defaults.body_timeout_seconds
            ),
            max_in_flight=_read_int(
                environ, INGEST_MAX_IN_FLIGHT_ENV, limit_defaults.max_in_flight
            ),
        ),
        read_limits=ReadLimitsSettings(
            search_per_project=_read_int(
                environ,
                SEARCH_CONCURRENCY_ENV,
                ReadLimitsSettings().search_per_project,
            )
        ),
        otlp_enabled=_read_bool(environ, "NOINXTRACE_OTLP_ENABLED", False),
    )


def load_password_settings(
    environ: Mapping[str, str] | None = None,
) -> PasswordSettings:
    """Read the Argon2id parameters. Command-line tools use this without the origins."""
    environ = os.environ if environ is None else environ
    defaults = PasswordSettings.__dataclass_fields__
    return PasswordSettings(
        memory_kib=_read_int(
            environ, ARGON2_MEMORY_ENV, defaults["memory_kib"].default
        ),
        time_cost=_read_int(environ, ARGON2_TIME_ENV, defaults["time_cost"].default),
        parallelism=_read_int(
            environ, ARGON2_PARALLELISM_ENV, defaults["parallelism"].default
        ),
        concurrency=_read_int(
            environ, ARGON2_CONCURRENCY_ENV, defaults["concurrency"].default
        ),
    )


METRICS_PORT_ENV = "NOINXTRACE_METRICS_PORT"
METRICS_HOST_ENV = "NOINXTRACE_METRICS_HOST"
_METRICS_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


@dataclass(frozen=True, slots=True)
class MetricsSettings:
    port: int | None = None
    host: str = "127.0.0.1"


def load_metrics_settings(environ: Mapping[str, str] | None = None) -> MetricsSettings:
    environ = os.environ if environ is None else environ
    if METRICS_PORT_ENV not in environ:
        return MetricsSettings()
    port = _read_int(environ, METRICS_PORT_ENV, 0)
    _check_range(METRICS_PORT_ENV, port, 1, 65535)
    host = environ.get(METRICS_HOST_ENV, MetricsSettings().host)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise SettingsError(f"{METRICS_HOST_ENV} requires an IP address") from None
    if "%" in host or not (
        address.is_loopback
        or any(address in network for network in _METRICS_PRIVATE_NETWORKS)
    ):
        raise SettingsError(
            f"{METRICS_HOST_ENV} requires a loopback or private address"
        )
    return MetricsSettings(port=port, host=str(address))
