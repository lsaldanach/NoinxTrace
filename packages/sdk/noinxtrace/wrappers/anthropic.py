"""Instrument Anthropic Messages clients without importing the provider SDK."""

from contextlib import suppress
from functools import wraps

from ..capture import _MAX_ITEMS, CaptureDiagnostics, CapturePolicy
from ._common import (
    _append_text,
    _AsyncIterableStream,
    _is_kind,
    _IterableStream,
    _multipart_text,
    _ProviderSpan,
)
from .openai import (
    _DEFAULT_POLICY,
    _field,
    _instrument,
    _items,
    _message,
    _Proxy,
)


def _text_content(value):
    return _multipart_text(value) if type(value) in (list, tuple) else value


class _AnthropicSpan(_ProviderSpan):
    _name = "anthropic.messages.create"
    _provider = "anthropic"

    def _project_input(self, message):
        return _message(
            _field(message, "role"), _text_content(_field(message, "content"))
        )

    def _record_message(self, message):
        self._update_metadata(
            _field(message, "model"),
            _field(message, "usage"),
            "input_tokens",
            "output_tokens",
        )
        if not (self._track_tools or self._policy.capture_output):
            return
        blocks = _field(message, "content")
        if self._track_tools:
            for index, block in enumerate(_items(blocks)[:_MAX_ITEMS]):
                self._record_block(index, block)
        if self._policy.capture_output and type(blocks) in (list, tuple):
            self._capture["output"] = [
                _message(_field(message, "role"), _multipart_text(blocks))
            ]

    def _record_block(self, index, block):
        if self._track_tools and _is_kind(block, "tool_use"):
            self._record_tool(index, block)

    def record(self, response, *, chunk=False):
        with suppress(Exception):
            if chunk:
                self._record_event(response)
            else:
                self._record_message(response)
                self._messages.clear()

    def _record_event(self, event):
        kind = _field(event, "type")
        if type(kind) is not str:
            return
        if kind == "message_start":
            self._record_message(_field(event, "message"))
            return
        if kind == "message_delta":
            self._update_metadata(
                None, _field(event, "usage"), "input_tokens", "output_tokens"
            )
            return
        if not (self._track_tools or self._policy.capture_output):
            return
        index = _field(event, "index")
        if type(index) is not int or not 0 <= index < _MAX_ITEMS:
            return
        if kind == "content_block_start":
            block = _field(event, "content_block")
            self._record_block(index, block)
            if self._policy.capture_output and _is_kind(block, "text"):
                self._record_text(index, _field(block, "text"))
        elif kind == "content_block_delta" and self._policy.capture_output:
            delta = _field(event, "delta")
            if _is_kind(delta, "text_delta"):
                self._record_text(index, _field(delta, "text"))

    def _record_text(self, index, piece):
        block = self._messages.setdefault(index, {"type": "text", "text": ""})
        block["text"] = _append_text(block["text"], piece)

    def _stream_output(self):
        blocks = [self._messages[index] for index in sorted(self._messages)]
        return [_message("assistant", _multipart_text(blocks))]


class _AnthropicManagerSpan(_AnthropicSpan):
    _name = "anthropic.messages.stream"


class _MessageStream:
    def _complete(self, message=None):
        if self._span._done:
            return
        if message is None:
            with suppress(Exception):
                message = self._wrapped.current_message_snapshot
        if message is not None:
            self._span.record(message)
        self._span.finish()


class _SyncMessageStream(_MessageStream, _IterableStream):
    @property
    def text_stream(self):
        with self._span.active():
            source = iter(self._wrapped.text_stream)
        while True:
            with self._span.active():
                try:
                    text = next(source)
                except StopIteration:
                    break
            yield text
        self._complete()

    def get_final_message(self):
        with self._span.active():
            message = self._wrapped.get_final_message()
        self._complete(message)
        return message

    def get_final_text(self):
        with self._span.active():
            text = self._wrapped.get_final_text()
        self._complete()
        return text

    def until_done(self):
        with self._span.active():
            result = self._wrapped.until_done()
        self._complete()
        return result


class _AsyncMessageStream(_MessageStream, _AsyncIterableStream):
    @property
    async def text_stream(self):
        with self._span.active():
            source = aiter(self._wrapped.text_stream)
        while True:
            with self._span.active():
                try:
                    text = await anext(source)
                except StopAsyncIteration:
                    break
            yield text
        self._complete()

    async def get_final_message(self):
        with self._span.active():
            message = await self._wrapped.get_final_message()
        self._complete(message)
        return message

    async def get_final_text(self):
        with self._span.active():
            text = await self._wrapped.get_final_text()
        self._complete()
        return text

    async def until_done(self):
        with self._span.active():
            result = await self._wrapped.until_done()
        self._complete()
        return result


def _instrument_manager(stream, policy):
    diagnostics = CaptureDiagnostics()

    @wraps(stream)
    def open_stream(*args, **kwargs):
        span = _AnthropicManagerSpan(policy, diagnostics, kwargs)
        with span.active():
            manager = stream(*args, **kwargs)
            if getattr(type(manager), "__aenter__", None) is not None:
                return _AsyncMessageStream(manager, span)
            return _SyncMessageStream(manager, span)

    return open_stream


class _AnthropicClient(_Proxy):
    def __init__(self, client, policy):
        super().__init__(client)
        self.messages = _Proxy(client.messages)
        self.messages.create = _instrument(
            client.messages.create,
            policy,
            _AnthropicSpan,
            _IterableStream,
            _AsyncIterableStream,
        )
        stream = getattr(client.messages, "stream", None)
        if stream is not None:
            self.messages.stream = _instrument_manager(stream, policy)

    def __enter__(self):
        self._wrapped.__enter__()
        return self

    def __exit__(self, exc_type, error, traceback):
        return self._wrapped.__exit__(exc_type, error, traceback)

    async def __aenter__(self):
        await self._wrapped.__aenter__()
        return self

    async def __aexit__(self, exc_type, error, traceback):
        return await self._wrapped.__aexit__(exc_type, error, traceback)


def wrap_anthropic(client, *, policy: CapturePolicy = _DEFAULT_POLICY):
    """Return an instrumented Anthropic client view."""
    if isinstance(client, _AnthropicClient):
        return client
    if type(policy) is not CapturePolicy:
        raise TypeError("policy must be a CapturePolicy")
    return _AnthropicClient(client, policy)
