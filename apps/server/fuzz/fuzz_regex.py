"""The bounded regex evaluator.

Raw inputs check that only EvaluationError escapes. Generated patterns check the
documented semantics against Python's re on short candidates.
"""

import re

import atheris
from _run import run

with atheris.instrument_imports(include=["app.evaluators"]):
    from app.evaluators._regex import regex_match
    from app.evaluators._result import EvaluationError

ALPHABET = "ab0-.^$*+?{}[]()|\\\n\r\té\U0001f9ea"
METACHARACTERS = "\\.^$*+?{}[]()|-"
CONTROLS = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
LIMITS = {"pattern_limit_exceeded", "regex_budget_exhausted"}


class Generator:
    """Build one expression in both dialects from fuzzer bytes.

    re backtracks, so groups and quantifiers are limited per expression and a
    group with a quantifier inside is never repeated. This keeps the reference
    fast. The engine under test needs no such limit.
    """

    def __init__(self, provider) -> None:
        self.provider = provider
        self.groups = 4
        self.quantifiers = 3

    def below(self, bound: int) -> int:
        return self.provider.ConsumeIntInRange(0, bound - 1)

    def char(self) -> str:
        return ALPHABET[self.below(len(ALPHABET))]

    def literal(self, char: str) -> str:
        if char in METACHARACTERS:
            return "\\" + char
        return CONTROLS.get(char, char)

    def character_class(self) -> tuple[str, str]:
        negated = "^" if self.below(2) else ""
        ours, theirs = [], []
        for _ in range(1 + self.below(3)):
            first, last = sorted((self.char(), self.char()))
            if self.below(2):
                ours.append(self.literal(first))
                theirs.append(re.escape(first))
            else:
                ours.append(f"{self.literal(first)}-{self.literal(last)}")
                theirs.append(f"{re.escape(first)}-{re.escape(last)}")
        return f"[{negated}{''.join(ours)}]", f"[{negated}{''.join(theirs)}]"

    def atom(self, depth: int) -> tuple[str, str]:
        kind = self.below(6 if depth < 2 and self.groups else 5)
        if kind == 0:
            return ".", "."
        if kind == 1:
            return "^", r"\A"
        if kind == 2:
            return "$", r"\Z"
        if kind == 3:
            return self.character_class()
        if kind == 4:
            char = self.char()
            return self.literal(char), re.escape(char)
        self.groups -= 1
        ours, theirs = self.expression(depth + 1)
        return f"({ours})", f"(?:{theirs})"

    def quantified(self, depth: int) -> tuple[str, str]:
        available = self.quantifiers
        ours, theirs = self.atom(depth)
        # Only "?" may follow a group that already holds a quantifier.
        choices = 2 if self.quantifiers < available else 6
        kind = self.below(choices) if self.quantifiers else 0
        self.quantifiers -= kind != 0
        low = self.below(3)
        suffix = ("", "?", "*", "+", f"{{{low}}}", f"{{{low},{low + self.below(3)}}}")
        # The group keeps quantified anchors valid for re.
        return ours + suffix[kind], f"(?:{theirs}){suffix[kind]}"

    def expression(self, depth: int = 0) -> tuple[str, str]:
        branches = []
        for _ in range(1 + self.below(2)):
            items = [self.quantified(depth) for _ in range(self.below(4))]
            branches.append(
                ("".join(item[0] for item in items), "".join(i[1] for i in items))
            )
        return "|".join(b[0] for b in branches), "|".join(b[1] for b in branches)


def raw(data: bytes) -> None:
    pattern, _, candidate = data.decode("utf-8", "surrogatepass").partition("\x1e")
    try:
        regex_match(pattern, candidate)
    except EvaluationError:
        pass


def differential(data: bytes) -> None:
    generator = Generator(atheris.FuzzedDataProvider(data))
    candidate = "".join(generator.char() for _ in range(generator.below(7)))
    ours, theirs = generator.expression()
    try:
        matched = regex_match(ours, candidate)
    except EvaluationError as error:
        # The generated pattern and candidate are valid; only limits may apply.
        assert error.code in LIMITS, (error.code, ours, candidate)
        return
    expected = re.fullmatch(theirs, candidate) is not None
    assert matched == expected, (ours, candidate, matched)


def test_one_input(data: bytes) -> None:
    if not data:
        return
    if data[0] & 1:
        try:
            raw(data[1:])
        except UnicodeDecodeError:
            return
    else:
        differential(data[1:])


if __name__ == "__main__":
    seeds = [
        b"\x01(a|b)*c{2,3}[^x-z]$\x1eababcc",
        b"\x01((a{32}){32})*\x1eaaaa",
        b"\x01(a*)*b\x1e" + b"a" * 64,
        bytes([0]) + bytes(range(64)),
    ]
    run(test_one_input, seeds, max_len=2_048)
