"""AES-256-GCM envelope primitives for capture encryption at rest.

Only ``AESGCM`` from ``cryptography`` and ``hmac`` from the standard library are
used. Every encryption draws a fresh 96-bit random nonce. The operator's key
encryption keys (KEKs) come from a mounted file or the environment, never from
the database. No exception here carries key material or captured text.
"""

import base64
import binascii
import hmac
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEKS_ENV = "NOINXTRACE_KEKS"
KEKS_FILE_ENV = "NOINXTRACE_KEKS_FILE"
FORMAT_VERSION = 1
KEY_BYTES = 32
NONCE_BYTES = 12
# NIST SP 800-38D caps random-nonce GCM at 2^32 encryptions per key. Each data
# key is stopped far below that.
MAX_KEY_USES = 2**28
DATA_PURPOSE = "data"
FINGERPRINT_PURPOSE = "fingerprint"
_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


class CryptoError(RuntimeError):
    """A key is missing or wrong, or stored data failed authentication."""


@dataclass(frozen=True, slots=True)
class KeyRing:
    """The operator keys by ID. ``current`` wraps; every entry can unwrap."""

    current: str
    keys: Mapping[str, bytes] = field(repr=False)

    def wrap(
        self, project_id: UUID, key_id: UUID, purpose: str, key: bytes
    ) -> tuple[str, bytes, bytes]:
        nonce = os.urandom(NONCE_BYTES)
        wrapped = AESGCM(self.keys[self.current]).encrypt(
            nonce, key, _wrap_aad(project_id, key_id, purpose)
        )
        return self.current, nonce, wrapped

    def unwrap(
        self,
        project_id: UUID,
        key_id: UUID,
        purpose: str,
        kek_id: str,
        nonce: bytes,
        wrapped: bytes,
    ) -> bytes:
        kek = self.keys.get(kek_id)
        if kek is None:
            raise CryptoError("A required operator key is not configured")
        try:
            return AESGCM(kek).decrypt(
                nonce, wrapped, _wrap_aad(project_id, key_id, purpose)
            )
        except (InvalidTag, ValueError):
            raise CryptoError("A wrapped key failed authentication") from None


def load_keyring(environ: Mapping[str, str] | None = None) -> KeyRing | None:
    """Read ``id:base64key`` entries, the first being current. None if unset."""
    environ = os.environ if environ is None else environ
    text = environ.get(KEKS_ENV) or None
    path = environ.get(KEKS_FILE_ENV) or None
    if text is not None and path is not None:
        raise CryptoError(f"Set only one of {KEKS_ENV} and {KEKS_FILE_ENV}")
    if path is not None:
        try:
            with open(path, "rb") as source:
                text = source.read(8192).decode("ascii")
        except (OSError, UnicodeDecodeError):
            raise CryptoError(f"{KEKS_FILE_ENV} cannot be read") from None
    if text is None:
        return None
    keys: dict[str, bytes] = {}
    for entry in text.replace(",", "\n").split():
        key_id, _, encoded = entry.partition(":")
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if not _KEY_ID.fullmatch(key_id) or len(key) != KEY_BYTES or key_id in keys:
            raise CryptoError("The operator key list is invalid")
        keys[key_id] = key
    if not keys:
        raise CryptoError("The operator key list is empty")
    return KeyRing(next(iter(keys)), keys)


def _encode(*parts: bytes) -> bytes:
    # Length prefixes keep the fields of the associated data unambiguous.
    return b"".join(len(part).to_bytes(4, "big") + part for part in parts)


def _wrap_aad(project_id: UUID, key_id: UUID, purpose: str) -> bytes:
    return _encode(
        b"noinxtrace-wrap",
        bytes([FORMAT_VERSION]),
        project_id.bytes,
        key_id.bytes,
        purpose.encode("ascii"),
    )


def _value_aad(
    key_id: UUID, project_id: UUID, trace_id: UUID, span_id: UUID, column: str
) -> bytes:
    return _encode(
        b"noinxtrace-value",
        bytes([FORMAT_VERSION]),
        key_id.bytes,
        project_id.bytes,
        trace_id.bytes,
        span_id.bytes,
        column.encode("ascii"),
    )


def seal(
    key: bytes,
    plaintext: bytes,
    *,
    key_id: UUID,
    project_id: UUID,
    trace_id: UUID,
    span_id: UUID,
    column: str,
) -> bytes:
    """Return version byte, nonce and ciphertext with tag. The key ID is stored apart."""
    nonce = os.urandom(NONCE_BYTES)
    aad = _value_aad(key_id, project_id, trace_id, span_id, column)
    return bytes([FORMAT_VERSION]) + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def unseal(
    key: bytes,
    sealed: bytes,
    *,
    key_id: UUID,
    project_id: UUID,
    trace_id: UUID,
    span_id: UUID,
    column: str,
) -> bytes:
    if not sealed or sealed[0] != FORMAT_VERSION:
        raise CryptoError("An encrypted value has an unknown format")
    aad = _value_aad(key_id, project_id, trace_id, span_id, column)
    try:
        return AESGCM(key).decrypt(
            sealed[1 : 1 + NONCE_BYTES], sealed[1 + NONCE_BYTES :], aad
        )
    except (InvalidTag, ValueError):
        raise CryptoError("An encrypted value failed authentication") from None


def keyed_fingerprint(key: bytes, digest: bytes) -> bytes:
    """Hide an ingest digest, which would otherwise let a guess be checked."""
    return hmac.digest(key, digest, "sha256")
