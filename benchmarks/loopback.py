"""Refuse any URL that does not point at this machine."""

from urllib.parse import urlsplit

_HOSTS = frozenset({"127.0.0.1", "::1"})


def require_loopback(url: str) -> str:
    """Return ``url`` if its host is a loopback literal and it has no query.

    Names such as ``localhost`` are refused because resolution can change, and
    query options are refused because drivers let them override the host.
    """
    parts = urlsplit(url)
    if parts.hostname not in _HOSTS or parts.query or parts.fragment:
        raise ValueError("benchmarks only use loopback URLs without query options")
    return url
