"""The credential filter in front of the search projection.

It checks what app/read/README.md states: a string with a listed credential shape
and a value under a credential key never reach the projected text. The filter
does not claim to find secrets of other shapes, so none are tested.
"""

import atheris
from _run import run

with atheris.instrument_imports(include=["app"]):
    from app.ingest.decode import decode
    from app.ingest.errors import IngestError
    from app.ingest.search_text import (
        _CONTROL,
        MAX_BODY_CHARS,
        extract_text,
        has_credential_shape,
        redact_projected_text,
    )


def _shapes() -> tuple[tuple[str, str], ...]:
    """Synthetic credentials as (text, part that must not survive).

    They are assembled here so that the source holds nothing that looks like one.
    """
    tail = "Qv7Lm2Xw9Rt4" * 3
    plain = [
        "nx" + "t_" + "0a" * 16 + "_" + tail,
        "s" + "k-" + tail,
        "ey" + "J" + tail[:12] + "." + tail[:10] + "." + tail[:10],
        "AK" + "IA" + "Q7" * 8,
        "gh" + "p_" + tail,
        "github" + "_pat_" + tail,
        "xo" + "xb-" + tail,
        "sk" + "_live_" + tail,
        "rk" + "_test_" + tail,
        "AI" + "za" + tail[:35],
    ]
    pairs = [(text, text) for text in plain]
    for scheme in ("Bear" + "er", "Bas" + "ic"):
        pairs.append((f"{scheme} {tail}", tail))
    for name in ("pass" + "word=", "api_" + "key: ", '"to' + 'ken": "'):
        pairs.append((name + tail, tail))
    for user in ("reader", ""):
        pairs.append((f"postgres://{user}:{tail}@db.test/app", tail))
    pairs.append(("-----BEGIN " + "PRIVATE KEY-----", "PRIVATE KEY"))
    return tuple(pairs)


SHAPES = _shapes()
SENSITIVE = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "auth",
    "cookie",
    "credential",
    "privatekey",
    "sessionid",
)
# Looks like no credential, so only the key rule can keep it out.
PLAIN_MARKER = "plainmarker" + "Zq9Xv3"


def check_body(body: str | None) -> None:
    if body is None:
        return
    assert 0 < len(body) <= MAX_BODY_CHARS
    assert body == body.strip()
    assert not _CONTROL.search(body)


def captured(value: object) -> str | None:
    body = extract_text({"state": "captured", "value": value})
    check_body(body)
    return body


def disguise(word: str, bits: int) -> str:
    """Vary case and add the separators that key matching ignores."""
    letters = []
    for index, letter in enumerate(word):
        letters.append(letter.upper() if bits >> index & 1 else letter)
        if bits >> (index + 3) & 7 == 7:
            letters.append("_-"[bits >> index & 1])
    return "".join(letters)


def test_one_input(data: bytes) -> None:
    if len(data) < 4:
        return
    choice, bits, payload = data[0], int.from_bytes(data[1:4], "big"), data[4:]
    text = payload.decode("utf-8", "replace")
    before, _, after = text.partition("\x1e")

    # Any text, and any decodable JSON as a captured value, is handled.
    has_credential_shape(text)
    check_body(captured(text))
    cleaned = redact_projected_text(text)
    if cleaned is not None:
        assert not has_credential_shape(cleaned)
        assert "[masked]" not in cleaned.lower()
    try:
        value = decode(payload)
    except IngestError:
        pass
    else:
        captured(value)
        for state in ("masked", "omitted"):
            assert extract_text({"state": state, "value": value}) is None

    # A known shape inside other text takes the whole string with it.
    secret, marker = SHAPES[choice % len(SHAPES)]
    if marker in before or marker in after:
        return
    mixed = f"{before} {secret} {after}"
    assert has_credential_shape(mixed), secret
    for body in (
        captured(mixed),
        captured({"note": [before, mixed, after]}),
        redact_projected_text(mixed),
    ):
        assert body is None or marker not in body, secret

    # A credential key hides everything below it, however deep.
    if PLAIN_MARKER in text:
        return
    key = before[:16] + disguise(SENSITIVE[choice % len(SENSITIVE)], bits) + after[:16]
    for value in (
        {key: PLAIN_MARKER},
        {key: [before, {"inner": [PLAIN_MARKER]}]},
        [{"outer": {key: {"a": {"b": PLAIN_MARKER}}}}, after],
    ):
        body = captured(value)
        assert body is None or PLAIN_MARKER not in body, key


if __name__ == "__main__":
    header = bytes(4)
    seeds = [
        header + b"the request was accepted\x1eand the answer was returned",
        header + b'{"messages": [{"role": "user", "content": "hello"}]}',
        header + b"Authorization: none; see https://example.test/a?b=1 [masked]",
        header + b"eyJ eyJaaaaaaaa.bbbbbbbb a://b:c password password: x",
    ]
    run(test_one_input, seeds, max_len=16_384)
