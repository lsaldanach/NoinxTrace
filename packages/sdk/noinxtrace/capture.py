"""Capture policy and bounded copying of untrusted telemetry values."""

import re
from dataclasses import dataclass
from itertools import islice
from threading import Lock

MAX_CAPTURE_DEPTH = 8
MAX_CAPTURE_WORK = 1024
MAX_SPAN_TEXT_BYTES = 32 * 1024

_MAX_MEMBERS = 32
_MAX_ITEMS = 64
_MAX_KEY_LENGTH = 64
_MAX_STRING_LENGTH = 4096
_MAX_SAFE_NUMBER = 2**53 - 1
_SKIP = object()
_MASKED = object()
_MASK_TEXT = "[masked]"
_KEY_SEPARATORS = str.maketrans("", "", "_-")
_RESERVED_PREFIXES = (
    "project",
    "tenant",
    "principal",
    "actor",
    "permission",
    "price",
    "cost",
    "budget",
    "job",
)
_SECRET_KEYS = (
    "authorization",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "cookie",
    "credential",
    "privatekey",
    "sessionid",
)
_RAW_SOURCE_KEYS = {
    "env",
    "environ",
    "environment",
    "environmentvariables",
    "headers",
    "rawheaders",
    "requestheaders",
    "responseheaders",
}
_SECRET_TEXT = re.compile(
    r"\bbearer[ \t]+[a-z0-9._~+/=-]+"
    r"|\b(?:sk|pk|api[_-]?key|token|secret)[_-][a-z0-9_-]{8,}"
    # A JWT: look for "eyJ" once per run, not at every start inside the run.
    r"|(?<![a-z0-9_-])(?=[a-z0-9_-]*?\beyJ[a-z0-9_-])"
    r"[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+"
    r"|\bnxt_[0-9a-f]{32}_"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\b(?:gh[oprsu]|github_pat)_[a-z0-9_]{20,}"
    r"|\bxox[abprs]-[a-z0-9-]{10,}"
    r"|\bAIza[0-9a-z_-]{35}"
    # Also covers DB_PASSWORD=x and quoted, possibly escaped, JSON keys.
    r"|(?<![a-z0-9])(?:api[_ -]?key|token|secret|passw(?:or)?d)"
    r"(?:\\{0,4}[\"'])?[ \t]*[:=][ \t]*\S"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\brk_(?:live|test)_[a-z0-9]{8,}"
    # URL user information with a password; the user name may be empty. Each
    # attempt starts at "://" and stops at the next slash, so scans stay linear.
    r"|(?<=[a-z0-9+.-])://[^\s/:@]*:[^\s/@]+@"
    # A digit, +, / or a lower-to-upper step tells base64 apart from prose.
    r"|\bbasic[ \t]+(?=(?-i:[A-Za-z0-9+/]*(?:[0-9+/]|[a-z][A-Z])))"
    r"[a-z0-9+/]{12,}",
    re.ASCII | re.IGNORECASE,
)


def _text_size(value: str) -> int | None:
    if "\x00" in value:
        return None
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _normalize_key(key: str) -> str:
    return key.casefold().translate(_KEY_SEPARATORS)


def _key_size(key: object) -> int | None:
    if type(key) is not str or not 1 <= len(key) <= _MAX_KEY_LENGTH:
        return None
    normalized = _normalize_key(key)
    if (
        normalized == "isadmin"
        or normalized.startswith(_RESERVED_PREFIXES)
        or normalized in _RAW_SOURCE_KEYS
    ):
        return None
    if _SECRET_TEXT.search(key):
        return None
    return _text_size(key)


@dataclass(frozen=True)
class CapturePolicy:
    """Opt in to each content class independently and version the policy."""

    version: int = 1
    capture_input: bool = False
    capture_output: bool = False
    attribute_keys: tuple[str, ...] = ()
    event_attribute_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.version) is not int or not 1 <= self.version <= 65_535:
            raise ValueError("invalid capture policy version")
        if (
            type(self.capture_input) is not bool
            or type(self.capture_output) is not bool
        ):
            raise ValueError("invalid capture policy flag")
        for keys in (self.attribute_keys, self.event_attribute_keys):
            if (
                type(keys) is not tuple
                or len(keys) > _MAX_MEMBERS
                or any(_key_size(key) is None for key in keys)
            ):
                raise ValueError("invalid capture attribute allowlist")


class CaptureDiagnostics:
    """Thread-safe aggregate counts for one SDK instance."""

    def __init__(self) -> None:
        self._drops = 0
        self._lock = Lock()

    @property
    def sanitizer_drops(self) -> int:
        with self._lock:
            return self._drops

    def _record_drop(self) -> None:
        with self._lock:
            self._drops += 1


class _Sanitizer:
    """One work and byte budget shared by all capture fields of a span."""

    def __init__(self, text_remaining: int) -> None:
        self.text_remaining = text_remaining
        self.work_remaining = MAX_CAPTURE_WORK
        self.truncated = False
        self._ancestors: set[int] = set()

    def envelope(self, value: object) -> dict:
        self.truncated = False
        clean = self._visit(value, 0)
        if clean is _MASKED:
            return {"state": "masked"}
        if clean is _SKIP:
            return {"state": "omitted"}
        return {"state": "truncated" if self.truncated else "captured", "value": clean}

    def attributes(self, value: object, keys: tuple[str, ...]) -> dict | None:
        if type(value) is dict and keys:
            clean = self._visit(value, 0, keys)
            if clean is not _SKIP:
                return clean or None
        return None

    def _skip(self) -> object:
        self.truncated = True
        return _SKIP

    def _step(self) -> bool:
        if self.work_remaining == 0:
            self.truncated = True
            return False
        self.work_remaining -= 1
        return True

    def _charge(self, size: int) -> bool:
        if size > self.text_remaining:
            self.truncated = True
            return False
        self.text_remaining -= size
        return True

    def _visit(self, value: object, depth: int, keys: tuple[str, ...] = ()) -> object:
        if not self._step():
            return _SKIP
        value_type = type(value)
        # Identity checks avoid equality hooks on the type of an unknown object.
        if value is None or value_type is bool:
            return value
        if value_type is int or value_type is float:
            if -_MAX_SAFE_NUMBER <= value <= _MAX_SAFE_NUMBER:
                return value
            return self._skip()
        if value_type is str:
            return self._string(value)
        if (
            value_type is not dict
            and value_type is not list
            and value_type is not tuple
        ):
            return self._skip()
        identity = id(value)
        if depth >= MAX_CAPTURE_DEPTH or identity in self._ancestors:
            return self._skip()
        self._ancestors.add(identity)
        try:
            if value_type is dict:
                return self._object(value, depth + 1, keys)
            return self._array(value, depth + 1)
        finally:
            self._ancestors.remove(identity)

    def _string(self, value: str) -> object:
        # Drop oversized strings whole so a cut cannot expose a partial secret.
        if len(value) > _MAX_STRING_LENGTH:
            return self._skip()
        size = _text_size(value)
        if size is None:
            return self._skip()
        if _SECRET_TEXT.search(value):
            return _MASKED
        return value if self._charge(size) else _SKIP

    def _replacement(self, value: object) -> object:
        if value is _MASKED:
            return _MASK_TEXT if self._charge(len(_MASK_TEXT)) else _SKIP
        return value

    def _object(self, value: dict, depth: int, keys: tuple[str, ...]) -> dict:
        if len(value) > _MAX_MEMBERS:
            self.truncated = True
        result = {}
        # Iterating items avoids key lookups that could invoke a hostile key's equality.
        for key, item in islice(value.items(), _MAX_MEMBERS):
            if not self._step():
                break
            if keys and (type(key) is not str or key not in keys):
                continue
            size = _key_size(key)
            if size is None:
                self._skip()
                continue
            if not self._charge(size):
                continue
            if any(part in _normalize_key(key) for part in _SECRET_KEYS):
                clean = _MASKED
            else:
                clean = self._visit(item, depth)
            clean = self._replacement(clean)
            if clean is _SKIP:
                self.text_remaining += size
            else:
                result[key] = clean
        return result

    def _array(self, value: list | tuple, depth: int) -> list:
        if len(value) > _MAX_ITEMS:
            self.truncated = True
        result = []
        for item in islice(value, _MAX_ITEMS):
            if self.work_remaining == 0:
                self.truncated = True
                break
            clean = self._replacement(self._visit(item, depth))
            if clean is not _SKIP:
                result.append(clean)
        return result
