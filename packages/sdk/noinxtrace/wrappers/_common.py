"""Shared projection and stream handling for provider client views."""

from contextlib import suppress
from re import compile

from ..capture import _MAX_ITEMS, _MAX_STRING_LENGTH, _SECRET_TEXT
from .openai import (
    _MAX_TOKENS,
    _OVERSIZED_TEXT,
    _AsyncStream,
    _field,
    _items,
    _model_label,
    _ModelSpan,
    _Stream,
    _text_parts,
)

_TOOL_METADATA = ("tool_call_count", "tool_names")
_TOOL_NAME = compile(r"[A-Za-z0-9_.-]{1,128}")


def _is_kind(record, kind):
    value = _field(record, "type")
    return type(value) is str and value == kind


def _multipart_text(blocks):
    if len(blocks) > _MAX_ITEMS:
        return _OVERSIZED_TEXT
    return _text_parts(
        [
            {"type": "text", "text": _field(block, "text")}
            for block in blocks
            if _is_kind(block, "text")
        ]
    )


def _append_text(previous, piece):
    if type(piece) is str:
        return previous + piece[: _MAX_STRING_LENGTH + 1 - len(previous)]
    return previous


class _ProviderSpan(_ModelSpan):
    def __init__(self, policy, diagnostics, arguments, positional=()):
        super().__init__(policy, diagnostics, {"model": arguments.get("model")})
        self._track_tools = any(key in policy.attribute_keys for key in _TOOL_METADATA)
        self._include_tool_names = "tool_names" in policy.attribute_keys
        self._tool_calls = {}
        messages = arguments.get("messages")
        if policy.capture_input and type(messages) in (list, tuple):
            with suppress(Exception):
                self._capture["input"] = [
                    self._project_input(item) for item in _items(messages)
                ]

    def _update_metadata(self, model, usage, input_key, output_key):
        label = _model_label(model)
        if label is not None:
            self._model = label
        for source, target in (
            (input_key, "input_tokens"),
            (output_key, "output_tokens"),
        ):
            count = _field(usage, source)
            if type(count) is int and 0 <= count <= _MAX_TOKENS:
                self._usage[target] = count

    def _record_tool(self, key, tool):
        name = _field(tool, "name") if self._include_tool_names else None
        label = None
        if (
            type(name) is str
            and _TOOL_NAME.fullmatch(name)
            and not _SECRET_TEXT.search(name)
        ):
            label = name
        if key in self._tool_calls:
            if label is not None:
                self._tool_calls[key] = label
        elif len(self._tool_calls) < _MAX_ITEMS:
            self._tool_calls[key] = label

    def _adapter_metadata(self):
        if not self._tool_calls:
            return {}
        names = list(dict.fromkeys(name for name in self._tool_calls.values() if name))
        attributes = {"tool_call_count": len(self._tool_calls)}
        if names:
            attributes["tool_names"] = names
        return {"attributes": attributes}


class _IterableStream(_Stream):
    def __next__(self):
        with self._span.active(StopIteration):
            if self._iterator is None:
                self._iterator = iter(self._wrapped)
            chunk = next(self._iterator)
        if not self._span._done:
            self._span.record(chunk, chunk=True)
        return chunk


class _AsyncIterableStream(_AsyncStream):
    async def __anext__(self):
        with self._span.active(StopAsyncIteration):
            if self._iterator is None:
                self._iterator = aiter(self._wrapped)
            chunk = await anext(self._iterator)
        if not self._span._done:
            self._span.record(chunk, chunk=True)
        return chunk
