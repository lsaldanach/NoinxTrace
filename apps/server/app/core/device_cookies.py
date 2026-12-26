"""Signed device cookies that give a known browser its own login budget.

This is the OWASP "device cookie" pattern. A value is
``v1.<nonce>.<expiry>.<mac>``. The MAC covers the normalized username, which is
not part of the value. A device cookie never authenticates: a valid one only
selects the counter a login attempt is held against.
"""

import base64
import hmac
import re
import secrets
from datetime import datetime

from app.core.ingest_keys import Peppers

DEVICE_COOKIE_SECONDS = 90 * 24 * 60 * 60
MAX_DEVICE_COOKIE_CHARACTERS = 128
_VALUE = re.compile(r"v1\.([A-Za-z0-9_-]{22})\.([0-9]{10})\.([A-Za-z0-9_-]{43})")


def _mac(peppers: Peppers, version: int, username: str, nonce: str, expiry: str) -> str:
    # Derive a separate key through the existing pepper API. This ID cannot be
    # issued as an ingest key ID (32 lowercase hex digits).
    key = peppers.digest(version, "login-device-cookie-v1", "")
    assert key is not None
    message = f"{username}\0{nonce}\0{expiry}".encode()
    tag = hmac.digest(key, message, "sha256")
    return base64.urlsafe_b64encode(tag).rstrip(b"=").decode("ascii")


def issue_device_cookie(peppers: Peppers, username: str, now: datetime) -> str:
    """Return a new value for a browser that just signed in as ``username``."""
    nonce = secrets.token_urlsafe(16)
    expiry = str(int(now.timestamp()) + DEVICE_COOKIE_SECONDS)
    mac = _mac(peppers, peppers.current_version, username, nonce, expiry)
    return f"v1.{nonce}.{expiry}.{mac}"


def device_nonce(
    peppers: Peppers, username: str, value: str | None, now: datetime
) -> str | None:
    """Return the nonce of a live cookie issued for ``username``, else None.

    Every configured pepper verifies, so a pepper change keeps known devices
    until the previous pepper is removed.
    """
    if value is None or len(value) > MAX_DEVICE_COOKIE_CHARACTERS:
        return None
    match = _VALUE.fullmatch(value)
    if match is None:
        return None
    nonce, expiry, mac = match.groups()
    if int(expiry) <= now.timestamp():
        return None
    for version in peppers.versions:
        if hmac.compare_digest(mac, _mac(peppers, version, username, nonce, expiry)):
            return nonce
    return None
