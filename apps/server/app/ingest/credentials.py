"""Recognize credential names and shapes before text reaches the search projection.

Standard library only: ``scripts/test_masking_parity.py`` loads this file and the
SDK capture filter without installing either package.
"""

import re

# A value is skipped when its nearest object key names a credential. These match
# anywhere in the key without its separators ("Api-Key", "x_AUTH_token").
_SENSITIVE_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "privatekey",
    "sessionid",
    "passphrase",
    "signature",
    "connectionstring",
    "accesskey",
    "cardnumber",
    "bearer",
    "authkey",
)
# Short names match only a whole word of the key, and the ones that also occur in
# ordinary field names only as its last word: "user_pin", never "pin_color".
_SECRET_WORDS = frozenset({"auth", "cvv", "dni", "dsn", "jwt", "oauth", "pwd", "ssn"})
_SECRET_LAST_WORDS = frozenset({"otp", "pass", "pin", "refresh", "session", "sig"})
# Separators and camelCase steps: "db_pwd", "userPwd", "APIKey".
_KEY_WORDS = re.compile(r"[\W_]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# A second, server-side filter. Masking happens in the SDK and free text can
# still carry credentials, so obvious credential shapes are dropped whole. This
# lowers risk and is not a guarantee: the opt-in remains the real control.
_CREDENTIAL = re.compile(
    r"""
    \bnxt_[0-9a-f]{32}_\S+
    | \bsk-[A-Za-z0-9_-]{16,}
    | \bbearer\s+[A-Za-z0-9._~+/=-]{16,}
    | -----BEGIN\ [A-Z\ ]*PRIVATE\ KEY
    # Check for a word-boundary eyJ only once per base64url run.
    | (?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?\beyJ[A-Za-z0-9_-]{8})
      [A-Za-z0-9_-]++\.[A-Za-z0-9_-]{8,}+\.[A-Za-z0-9_-]{8,}
    | \bAKIA[0-9A-Z]{16}\b
    | \b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}
    | \bgithub_pat_[A-Za-z0-9_]{20,}
    | \bxox[abprs]-[A-Za-z0-9-]{10,}
    | \b[sr]k_(?:live|test)_[A-Za-z0-9]{8,}
    | \bAIza[0-9A-Za-z_-]{35}
    # Check for a valid scheme start once per run of scheme characters.
    | (?<![a-z0-9+.-])(?=[a-z0-9+.-]*?\b[a-z])
      [a-z0-9+.-]++://[^\s/:@]*:[^\s/@]+@
    | \bbasic\s+(?=(?-i:[A-Za-z0-9+/]*(?:[0-9+/]|[a-z][A-Z])))[A-Za-z0-9+/]{12,}={0,2}
    # The optional quote covers JSON keys, also inside an escaped string.
    | (?:password|passwd|secret|api[_-]?key|token|passphrase
        |(?:access|account)[_-]?key(?:[_-]?id)?|x-auth|x-(?:amz|goog)-signature)
      (?:\\{0,4}["'])?\s*[:=]\s*\S{6,}
    | (?<![a-z0-9])pwd(?:\\{0,4}["'])?\s*[:=]\s*\S{6,}
    # "pass: yes" is a verdict, so "pass" counts only with "=".
    | (?<![a-z0-9])pass(?:\\{0,4}["'])?\s*=\s*\S{6,}
    # Signed URLs.
    | [?&](?:sig|signature)=[^&\s"']{6}
    # Cookie and Set-Cookie headers carry name=value; the name length is bounded.
    | cookie(?:\\{0,4}["'])?[ \t]*:[ \t]*(?:\\{0,4}["'])?[^\s=;:,"']{1,128}=
    | hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/+-]{10}
    | \bglpat-[A-Za-z0-9_-]{20}
    | \b(?:hf|gsk|npm)_[A-Za-z0-9]{20}
    | \bwhsec_[A-Za-z0-9+/]{16}
    | \bya29\.[A-Za-z0-9_-]{16}
    """,
    re.IGNORECASE | re.VERBOSE,
)
# Digits with single spaces or hyphens between them; card numbers are cut from these.
_DIGIT_RUN = re.compile(r"[0-9]+(?:[ -][0-9]+)*")


def _sensitive_key(key: str) -> bool:
    words = [word.casefold() for word in _KEY_WORDS.split(key) if word]
    joined = "".join(words)
    return (
        any(part in joined for part in _SENSITIVE_KEYS)
        or not _SECRET_WORDS.isdisjoint(words)
        or (bool(words) and words[-1] in _SECRET_LAST_WORDS)
    )


def _luhn(digits: str) -> bool:
    total = 0
    for position, digit in enumerate(reversed(digits)):
        value = int(digit) * (1 + position % 2)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _card_at(groups: list[str], first: int, end: int) -> bool:
    """Report whether a card number starts at groups[first] and stops before end."""
    # Networks in common use start with 2 to 6, which also leaves out Unix times.
    if groups[first][0] not in "23456":
        return False
    digits = ""
    for index in range(first, end):
        size = len(groups[index])
        # Written apart, a card opens with four digits and has no group over seven.
        if index > first and size > 7:
            break
        digits += groups[index]
        if len(digits) > 19:
            break
        if len(digits) >= 13 and _luhn(digits):
            return True
        if len(groups[first]) != 4 or size < 4:
            break
    return False


def _in_word(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _has_card(text: str) -> bool:
    for run in _DIGIT_RUN.finditer(text):
        if run.end() - run.start() < 13:
            continue
        start, stop = run.span()
        groups = run[0].replace("-", " ").split(" ")
        first, end = 0, len(groups)
        # A group that touches a letter or a decimal point is part of another token.
        before = text[max(start - 2, 0) : start]
        if before and (
            _in_word(before[-1])
            or (len(before) == 2 and before[1] == "." and before[0].isdigit())
        ):
            first = 1
        after = text[stop : stop + 2]
        if after and (
            _in_word(after[0])
            or (len(after) == 2 and after[0] == "." and after[1].isdigit())
        ):
            end -= 1
        if any(_card_at(groups, index, end) for index in range(first, end)):
            return True
    return False


def has_credential_shape(text: str) -> bool:
    """Report whether the text contains an obvious credential or card number."""
    return _CREDENTIAL.search(text) is not None or _has_card(text)
