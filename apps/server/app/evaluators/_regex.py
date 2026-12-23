"""Compile a small regex grammar to a bounded Thompson NFA."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ._result import EvaluationError

MAX_PATTERN_CHARS = 512
MAX_GROUP_DEPTH = 16
MAX_PATTERN_NODES = 256
MAX_CLASS_RANGES = 32
MAX_REPEAT = 32
MAX_INSTRUCTIONS = 512
MAX_INPUT_BYTES = 16 * 1024
MATCH_STEP_BUDGET = 200_000

_ESCAPES = {"n": "\n", "r": "\r", "t": "\t"}
_METACHARACTERS = r"\.^$*+?{}[]()|-"


@dataclass(frozen=True, slots=True)
class _Atom:
    kind: Literal["literal", "class", "dot", "start", "end"]
    literal: str = ""
    ranges: tuple[tuple[str, str], ...] = ()
    negated: bool = False

    def accepts(self, char: str) -> bool:
        if self.kind == "literal":
            return char == self.literal
        if self.kind == "dot":
            return char != "\n"
        return any(start <= char <= end for start, end in self.ranges) != self.negated


@dataclass(frozen=True, slots=True)
class _Sequence:
    items: tuple[_Node, ...]


@dataclass(frozen=True, slots=True)
class _Alternation:
    branches: tuple[_Node, ...]


@dataclass(frozen=True, slots=True)
class _Repeat:
    item: _Node
    minimum: int
    maximum: int | None


type _Node = _Atom | _Sequence | _Alternation | _Repeat


class _Parser:
    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.index = 0
        self.nodes = 0

    def _peek(self) -> str:
        return self.pattern[self.index : self.index + 1]

    def _take(self) -> str:
        token = self._peek()
        if not token:
            raise EvaluationError("invalid_pattern")
        self.index += 1
        return token

    def _consume(self, token: str) -> bool:
        if self._peek() != token:
            return False
        self.index += 1
        return True

    def _node(self, node: _Node) -> _Node:
        self.nodes += 1
        if self.nodes > MAX_PATTERN_NODES:
            raise EvaluationError("pattern_limit_exceeded")
        return node

    def parse(self) -> _Node:
        node = self._alternation(depth=0)
        if self._peek():
            raise EvaluationError("invalid_pattern")
        return node

    def _alternation(self, depth: int) -> _Node:
        branches = [self._sequence(depth)]
        while self._consume("|"):
            branches.append(self._sequence(depth))
        if len(branches) == 1:
            return branches[0]
        return self._node(_Alternation(tuple(branches)))

    def _sequence(self, depth: int) -> _Node:
        items = []
        while self._peek() not in ("", ")", "|"):
            items.append(self._quantify(self._atom(depth)))
        if len(items) == 1:
            return items[0]
        return self._node(_Sequence(tuple(items)))

    def _atom(self, depth: int) -> _Node:
        token = self._take()
        match token:
            case "(":
                if depth == MAX_GROUP_DEPTH:
                    raise EvaluationError("pattern_limit_exceeded")
                node = self._alternation(depth + 1)
                if not self._consume(")"):
                    raise EvaluationError("invalid_pattern")
                return node
            case "[":
                return self._node(self._character_class())
            case ".":
                return self._node(_Atom("dot"))
            case "^":
                return self._node(_Atom("start"))
            case "$":
                return self._node(_Atom("end"))
            case "\\":
                token = self._escaped()
            case "*" | "+" | "?" | "{" | "}" | "]":
                raise EvaluationError("invalid_pattern")
        return self._node(_Atom("literal", literal=token))

    def _escaped(self) -> str:
        token = self._take()
        if token in _ESCAPES:
            return _ESCAPES[token]
        if token in _METACHARACTERS:
            return token
        raise EvaluationError("invalid_pattern")

    def _class_char(self) -> str:
        token = self._take()
        if token == "\\":  # noqa: S105
            return self._escaped()
        if token in "[]-":  # noqa: S105
            raise EvaluationError("invalid_pattern")
        return token

    def _character_class(self) -> _Atom:
        negated = self._consume("^")
        ranges = []
        while not self._consume("]"):
            if len(ranges) == MAX_CLASS_RANGES:
                raise EvaluationError("pattern_limit_exceeded")
            start = self._class_char()
            end = self._class_char() if self._consume("-") else start
            if end < start:
                raise EvaluationError("invalid_pattern")
            ranges.append((start, end))
        if not ranges:
            raise EvaluationError("invalid_pattern")
        return _Atom("class", ranges=tuple(ranges), negated=negated)

    def _number(self) -> int:
        if not "0" <= self._peek() <= "9":
            raise EvaluationError("invalid_pattern")
        value = 0
        while "0" <= (digit := self._peek()) <= "9":
            self.index += 1
            value = value * 10 + int(digit)
            if value > MAX_REPEAT:
                raise EvaluationError("pattern_limit_exceeded")
        return value

    def _quantify(self, item: _Node) -> _Node:
        match self._peek():
            case "*":
                self.index += 1
                repeat = _Repeat(item, 0, None)
            case "+":
                self.index += 1
                repeat = _Repeat(item, 1, None)
            case "?":
                self.index += 1
                repeat = _Repeat(item, 0, 1)
            case "{":
                self.index += 1
                minimum = self._number()
                maximum = self._number() if self._consume(",") else minimum
                if not self._consume("}") or maximum < minimum:
                    raise EvaluationError("invalid_pattern")
                repeat = _Repeat(item, minimum, maximum)
            case _:
                return item
        return self._node(repeat)


@dataclass(frozen=True, slots=True)
class _Split:
    first: int
    second: int


@dataclass(frozen=True, slots=True)
class _Transition:
    atom: _Atom
    following: int


class _Compiler:
    def __init__(self) -> None:
        # Charge every AST expansion, including zero-width nodes that emit
        # nothing. Nested counted repeats can multiply those visits as well.
        self.expansions = MAX_INSTRUCTIONS
        self.program: list[_Transition | _Split | None] = []

    def emit(self, instruction: _Transition | _Split | None) -> int:
        if len(self.program) == MAX_INSTRUCTIONS:
            raise EvaluationError("pattern_limit_exceeded")
        address = len(self.program)
        self.program.append(instruction)
        return address

    def compile(self, node: _Node, following: int) -> int:
        self.expansions -= 1
        if self.expansions < 0:
            raise EvaluationError("pattern_limit_exceeded")
        if isinstance(node, _Atom):
            return self.emit(_Transition(node, following))
        if isinstance(node, _Sequence):
            for item in reversed(node.items):
                following = self.compile(item, following)
            return following
        if isinstance(node, _Alternation):
            branch = self.compile(node.branches[-1], following)
            for item in reversed(node.branches[:-1]):
                branch = self.emit(_Split(self.compile(item, following), branch))
            return branch
        return self._repeat(node, following)

    def _repeat(self, node: _Repeat, following: int) -> int:
        start = following
        if node.maximum is None:
            start = self.emit(None)
            body = self.compile(node.item, start)
            self.program[start] = _Split(body, following)
        else:
            for _ in range(node.maximum - node.minimum):
                body = self.compile(node.item, start)
                start = self.emit(_Split(body, following))
        for _ in range(node.minimum):
            start = self.compile(node.item, start)
        return start


def _run(program: list[_Transition | _Split | None], start: int, value: str) -> bool:
    # Process each instruction at most once per input position, including
    # those reached through zero-width cycles. No path-local backtracking.
    pending = [start]
    remaining = MATCH_STEP_BUDGET
    end = len(value)
    for position in range(end + 1):
        char = value[position] if position < end else None
        seen = set()
        following = []
        while pending:
            address = pending.pop()
            if address in seen:
                continue
            seen.add(address)
            instruction = program[address]
            remaining -= 1
            if isinstance(instruction, _Transition):
                remaining -= len(instruction.atom.ranges)
            if remaining < 0:
                raise EvaluationError("regex_budget_exhausted")
            if instruction is None:
                if position == end:
                    return True
            elif isinstance(instruction, _Split):
                pending.append(instruction.second)
                pending.append(instruction.first)
            elif instruction.atom.kind == "start":
                if position == 0:
                    pending.append(instruction.following)
            elif instruction.atom.kind == "end":
                if position == end:
                    pending.append(instruction.following)
            elif char is not None and instruction.atom.accepts(char):
                following.append(instruction.following)
        if not following:
            return False
        pending = following
    return False


def regex_match(pattern: str, candidate: object) -> bool:
    if len(pattern) > MAX_PATTERN_CHARS:
        raise EvaluationError("pattern_limit_exceeded")
    try:
        pattern.encode("utf-8")
    except UnicodeEncodeError:
        raise EvaluationError("invalid_pattern") from None
    if "\x00" in pattern:
        raise EvaluationError("invalid_pattern")
    compiler = _Compiler()
    accept = compiler.emit(None)
    start = compiler.compile(_Parser(pattern).parse(), accept)
    if type(candidate) is not str:
        raise EvaluationError("invalid_input")
    if len(candidate) > MAX_INPUT_BYTES:
        raise EvaluationError("input_limit_exceeded")
    try:
        size = len(candidate.encode("utf-8"))
    except UnicodeEncodeError:
        raise EvaluationError("invalid_input") from None
    if size > MAX_INPUT_BYTES:
        raise EvaluationError("input_limit_exceeded")
    if "\x00" in candidate:
        raise EvaluationError("invalid_input")
    return _run(compiler.program, start, candidate)
