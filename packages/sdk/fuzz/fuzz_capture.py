"""Capture filtering of untrusted values through the span builder.

It checks what the capture policy in noinxtrace/README.md states: content never
raises, a value under a credential key or with a listed credential shape never
appears, and the result stays within the size and depth limits. Masking is
documented as best effort, so secrets of other shapes are not tested.
"""

import json

import atheris
from _run import run

with atheris.instrument_imports(include=["noinxtrace"]):
    from noinxtrace.capture import (
        MAX_CAPTURE_DEPTH,
        MAX_SPAN_TEXT_BYTES,
        CaptureDiagnostics,
        CapturePolicy,
    )
    from noinxtrace.schemas import SpanEvent, build_span

SAFE = 2**53 - 1
SENSITIVE = (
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
# Looks like no credential, so only the key rule can keep it out.
PLAIN_MARKER = "plainmarker" + "Zq9Xv3"
POLICY = CapturePolicy(
    capture_input=True,
    capture_output=True,
    attribute_keys=("data", "api_key", "session-id", "nested"),
    event_attribute_keys=("data", "Password", "nested"),
)


def _shapes() -> tuple[tuple[str, str], ...]:
    """Synthetic credentials as (text, part that must not survive).

    They are assembled here so that the source holds nothing that looks like one.
    """
    tail = "Qv7Lm2Xw9Rt4" * 3
    plain = [
        "nx" + "t_" + "0a" * 16 + "_" + tail,
        "s" + "k-" + tail,
        "p" + "k_" + tail,
        "ey" + "J" + tail[:12] + "." + tail[:10] + "." + tail[:10],
        "AK" + "IA" + "Q7" * 8,
        "gh" + "p_" + tail,
        "github" + "_pat_" + tail,
        "xo" + "xb-" + tail,
        "rk" + "_test_" + tail,
        "AI" + "za" + tail[:35],
    ]
    pairs = [(text, text) for text in plain]
    for scheme in ("Bear" + "er", "Bas" + "ic"):
        pairs.append((f"{scheme} {tail}", tail))
    for name in ("pass" + "word=", "api_" + "key: ", '"to' + 'ken": "', "DB_PASS"):
        separator = "WORD=" if name == "DB_PASS" else ""
        pairs.append((name + separator + tail, tail))
    for user in ("reader", ""):
        pairs.append((f"postgres://{user}:{tail}@db.test/app", tail))
    pairs.append(("-----BEGIN " + "PRIVATE KEY-----", "PRIVATE KEY"))
    return tuple(pairs)


SHAPES = _shapes()


class Hostile:
    """An object that must be skipped without running any of its code."""

    def _forbidden(self, *_):
        raise AssertionError("capture ran code of an unknown object")

    __repr__ = __str__ = __iter__ = __len__ = __getitem__ = _forbidden
    __bool__ = __hash__ = __eq__ = _forbidden


class HostileText(str):
    def _forbidden(self, *_):
        raise AssertionError("capture ran code of a str subclass")

    __len__ = __contains__ = __getitem__ = encode = casefold = _forbidden


class Values:
    """Build Python values, including ones that JSON cannot express."""

    def __init__(self, provider) -> None:
        self.provider = provider
        self.budget = 200

    def below(self, bound: int) -> int:
        return self.provider.ConsumeIntInRange(0, bound - 1)

    def text(self) -> str:
        text = self.provider.ConsumeUnicode(self.below(48))
        # Long strings reach the length, byte and regular expression limits.
        if self.below(8) == 0:
            text = (text or "a") * (1 + self.below(5000 // (len(text) or 1)))
        return text

    def key(self) -> object:
        kind = self.below(10)
        if kind == 0:
            return ("data", "nested", "api_key", "env", "headers", "costly")[
                self.below(6)
            ]
        if kind == 1:
            return self.below(100)
        return self.text()

    def value(self, depth: int = 0) -> object:
        self.budget -= 1
        kind = self.below(15 if depth < 11 and self.budget > 0 else 9)
        if kind == 0:
            return (None, True, False)[self.below(3)]
        if kind == 1:
            return self.provider.ConsumeInt(9)
        if kind == 2:
            return self.provider.ConsumeFloat()
        if kind == 3:
            return self.provider.ConsumeBytes(self.below(16))
        if kind == 4:
            return Hostile()
        if kind == 5:
            return HostileText("hostile")
        if kind < 9:
            return self.text()
        if kind == 9:
            return [self.value(depth + 1) for _ in range(self.below(5))]
        if kind == 10:
            return tuple(self.value(depth + 1) for _ in range(self.below(5)))
        if kind == 11:
            result = {}
            for _ in range(self.below(5)):
                result[self.key()] = self.value(depth + 1)
            return result
        if kind == 12:
            # Wide and shared containers reach the member and work limits.
            return [self.value(depth + 1)] * self.below(100)
        if kind == 13:
            item = self.value(depth + 1)
            return {f"k{index}": item for index in range(self.below(48))}
        cycle: list = [self.value(depth + 1)]
        cycle.append(cycle)
        return cycle


def text_bytes(value: object) -> int:
    if type(value) is dict:
        return sum(len(key.encode()) + text_bytes(item) for key, item in value.items())
    if type(value) is list:
        return sum(map(text_bytes, value))
    return len(value.encode()) if type(value) is str else 0


def check_content(value: object, depth: int = 0) -> None:
    """Check one captured value against the documented limits."""
    if type(value) is dict or type(value) is list:
        assert depth < MAX_CAPTURE_DEPTH
        if type(value) is dict:
            assert len(value) <= 32
            assert all(type(key) is str and 1 <= len(key) <= 64 for key in value)
            value = value.values()
        else:
            assert len(value) <= 64
        for item in value:
            check_content(item, depth + 1)
    elif type(value) is str:
        assert len(value) <= 4096
    elif type(value) is int or type(value) is float:
        assert -SAFE <= value <= SAFE
    else:
        assert value is None or type(value) is bool, type(value)


def capture(input_value, output_value, attributes, marker: str | None) -> None:
    diagnostics = CaptureDiagnostics()
    span = build_span(
        trace_id="00000000-0000-4000-8000-000000000001",
        span_id="00000000-0000-4000-8000-000000000002",
        parent_span_id=None,
        name="fuzz",
        kind="custom",
        status="success",
        started_at="2026-01-05T17:32:01.123456Z",
        duration_ns=1,
        diagnostics=diagnostics,
        policy=POLICY,
        events=(SpanEvent("event", 0, attributes), SpanEvent("event", 1, output_value)),
        attributes=attributes,
        input=input_value,
        output=output_value,
    )
    # A drop means the filter raised and the builder swallowed the error.
    assert diagnostics.sanitizer_drops == 0
    encoded = json.dumps(span, ensure_ascii=False, allow_nan=False)
    encoded.encode("utf-8")
    assert text_bytes(span) <= MAX_SPAN_TEXT_BYTES
    for field in ("input", "output"):
        envelope = span[field]
        assert envelope["state"] in {"captured", "truncated", "masked", "omitted"}
        assert ("value" in envelope) == (envelope["state"] in {"captured", "truncated"})
        check_content(envelope.get("value"))
    for record in (span, *span["events"]):
        check_content(record.get("attributes", {}))
    if marker is not None:
        assert marker not in encoded, marker


def disguise(word: str, bits: int) -> str:
    """Vary case and add the separators that key matching ignores."""
    letters = []
    for index, letter in enumerate(word):
        letters.append(letter.upper() if bits >> index & 1 else letter)
        if bits >> (index + 3) & 7 == 7:
            letters.append("_-"[bits >> index & 1])
    return "".join(letters)


def strings(value: object, seen: set[int] | None = None):
    """Yield the plain strings of a built value without running unknown code."""
    seen = set() if seen is None else seen
    if type(value) is str:
        yield value
    elif type(value) in (dict, list, tuple) and id(value) not in seen:
        seen.add(id(value))
        items = [*value.keys(), *value.values()] if type(value) is dict else value
        for item in items:
            yield from strings(item, seen)


def arbitrary(provider) -> None:
    values = Values(provider)
    attributes = {"data": values.value(), "nested": values.value()}
    attributes["api_key"] = values.value()
    capture(values.value(), values.value(), attributes, None)


def secrets(provider) -> None:
    values = Values(provider)
    choice = values.below(len(SHAPES))
    before, after = values.text(), values.text()
    other = values.value()
    bits = provider.ConsumeUInt(3)
    # Keep the fuzzer's own values from holding the marker by chance.
    secret, marker = SHAPES[choice]
    chance = [before, after, *strings(other)]
    if any(part in text for text in chance for part in (marker, PLAIN_MARKER)):
        return

    if values.below(2):
        # A known shape inside other text, or as a key.
        mixed = f"{before} {secret} {after}"
        holder = (mixed, [mixed, other], {"note": mixed}, {secret: other})[
            values.below(4)
        ]
    else:
        # A value under a credential key, whatever it is.
        marker = PLAIN_MARKER
        word = SENSITIVE[choice % len(SENSITIVE)]
        key = before[:8] + disguise(word, bits) + after[:8]
        value = (marker, [marker], {"a": marker})[values.below(3)]
        holder = {key: value, "other": other, "api_key": value}
    # Input, output, attributes and event attributes all go through the filter.
    attributes = {"data": holder, "api_key": holder, "nested": [holder]}
    capture(holder, [{"deep": holder}], attributes, marker)


def from_json(data: bytes) -> None:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return
    capture(value, value, {"data": value, "nested": value}, None)


def test_one_input(data: bytes) -> None:
    if not data:
        return
    kind, rest = data[0] % 3, data[1:]
    if kind == 2:
        from_json(rest)
    else:
        (arbitrary, secrets)[kind](atheris.FuzzedDataProvider(rest))


if __name__ == "__main__":
    seeds = [
        b"\x00" + bytes(range(96)),
        b"\x01" + bytes(range(96)),
        b'\x02{"messages": [{"role": "user", "content": "hello"}], "n": 1.5}',
        b'\x02[{"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}}}]',
        b"\x02" + json.dumps(["x" * 4000] * 12).encode(),
    ]
    run(test_one_input, seeds, max_len=4_096)
