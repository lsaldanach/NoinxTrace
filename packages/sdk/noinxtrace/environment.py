"""Configure export from environment variables."""

import os
import stat

from .context import _current_sink, init
from .exporter import BatchExporter, ExporterConfig, HttpTransport

_ENDPOINT_ENV = "NOINXTRACE_ENDPOINT"
_KEY_ENV = "NOINXTRACE_INGEST_KEY"
_KEY_FILE_ENV = "NOINXTRACE_INGEST_KEY_FILE"
_DEFAULT_ENDPOINT = "http://127.0.0.1:8000/v1/ingest"
# A key has at most 256 characters. The rest is room for surrounding whitespace.
_MAX_KEY_FILE_BYTES = 1024

# The exporter installed here and the settings it was built from.
_installed: tuple[BatchExporter, tuple[str, str]] | None = None


def _read_key_file(path: str) -> str | None:
    """Return the stripped content of a small regular file, or None."""
    # O_NONBLOCK keeps a FIFO from blocking the open. Permissions are not
    # checked: containers commonly mount secrets as 0444.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            data = source.read(_MAX_KEY_FILE_BYTES + 1)
    except (OSError, ValueError):
        return None
    if len(data) > _MAX_KEY_FILE_BYTES:
        return None
    # latin-1 cannot fail, so no decoding error can carry the content. The
    # transport rejects anything outside printable ASCII.
    return data.strip().decode("latin-1")


def init_from_env() -> bool:
    """Export spans as configured by ``NOINXTRACE_*`` environment variables.

    ``NOINXTRACE_INGEST_KEY`` or ``NOINXTRACE_INGEST_KEY_FILE`` turns export on.
    ``NOINXTRACE_ENDPOINT`` defaults to the local stack. An empty variable
    counts as unset. Without a key, return False and leave the current sink.
    Return True when the exporter is installed. Raise ``ValueError`` when the
    settings are invalid. Plain HTTP is accepted for loopback hosts only.
    """
    global _installed
    key = os.environ.get(_KEY_ENV) or None
    path = os.environ.get(_KEY_FILE_ENV) or None
    if key is not None and path is not None:
        raise ValueError(f"set only one of {_KEY_ENV} and {_KEY_FILE_ENV}")
    if path is not None:
        key = _read_key_file(path)
        if key is None:
            # The path is left out in case a key was put there by mistake.
            raise ValueError(f"{_KEY_FILE_ENV} cannot be read as a small regular file")
    elif key is None:
        return False
    else:
        key = key.strip()
    endpoint = os.environ.get(_ENDPOINT_ENV) or _DEFAULT_ENDPOINT
    settings = (endpoint, key)

    previous = None
    if _installed is not None:
        previous, previous_settings = _installed
        state = previous.diagnostics()
        if (
            previous_settings == settings
            and _current_sink() is previous
            and not state.closed
            and not state.suspended
        ):
            return True

    exporter = BatchExporter(HttpTransport(endpoint, key))
    init(exporter)
    _installed = (exporter, settings)
    if previous is not None:
        # The caller holds no reference to it, so stop its thread here.
        previous.shutdown(ExporterConfig().shutdown_timeout)
    return True
