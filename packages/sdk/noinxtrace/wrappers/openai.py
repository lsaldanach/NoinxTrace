"""Instrument the OpenAI Python v1 Chat Completions client by duck typing."""

import re
from contextlib import contextmanager, suppress
from functools import wraps
from inspect import isawaitable, iscoroutinefunction, unwrap
from threading import Lock

from ..capture import (
    _MAX_ITEMS,
    _MAX_STRING_LENGTH,
    _SECRET_TEXT,
    CaptureDiagnostics,
    CapturePolicy,
)
from ..context import _current_scope, _Scope
from ..schemas import SpanEvent, build_span

_NAME = "openai.chat.completions.create"
_DEFAULT_POLICY = CapturePolicy()
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ROLES = ("assistant", "developer", "function", "system", "tool", "user")
_MAX_TOKENS = 2_147_483_647
_OVERSIZED_TEXT = " " * (_MAX_STRING_LENGTH + 1)


def _field(record, name):
    return record.get(name) if type(record) is dict else getattr(record, name, None)


def _model_label(value):
    if (
        type(value) is str
        and _MODEL.fullmatch(value)
        and not _SECRET_TEXT.search(value)
    ):
        return value
    return None


def _role(value):
    return value if type(value) is str and value in _ROLES else None


def _items(value):
    if type(value) is list or type(value) is tuple:
        return value[: _MAX_ITEMS + 1]
    return ()


def _text(value):
    # Let the sanitizer recognize oversized text without copying or retaining it.
    return _OVERSIZED_TEXT if len(value) > _MAX_STRING_LENGTH else value


def _message(role, content):
    message = {}
    role = _role(role)
    if role is not None:
        message["role"] = role
    if type(content) is str:
        message["content"] = _text(content)
    return message


def _input_message(record):
    if type(record) is not dict:
        return {}
    content = record.get("content")
    message = _message(record.get("role"), content)
    if type(content) is list or type(content) is tuple:
        text = _text_parts(content)
        if text is not None:
            message["content"] = text
    return message


def _text_parts(content):
    if len(content) > _MAX_ITEMS:
        return _OVERSIZED_TEXT
    parts = []
    remaining = _MAX_STRING_LENGTH
    for part in content:
        if type(part) is not dict:
            continue
        kind = part.get("type")
        if type(kind) is not str or kind != "text":
            continue
        value = part.get("text")
        if type(value) is str:
            remaining -= len(value)
            if remaining < 0:
                return _OVERSIZED_TEXT
            parts.append(value)
    if not parts:
        return None
    # Check for credentials split within a word before inserting separators.
    compact = "".join(parts)
    if _SECRET_TEXT.search(compact):
        return compact
    # A preceding text part can hide the boundary at the start of a split key.
    offset = 0
    for part in parts[:-1]:
        offset += len(part)
        suffix = compact[offset:]
        if _SECRET_TEXT.match(suffix):
            return suffix
    return _text(" ".join(parts))


class _ModelSpan:
    _name = _NAME
    _provider = "openai"

    def __init__(self, policy, diagnostics, arguments, positional=()):
        self._scope = _Scope(self._name, "model")
        self._sink = self._scope._sink
        self._policy = policy
        self._diagnostics = diagnostics
        self._finish_lock = Lock()
        self._done = False
        self._closed_early = False
        self._model = _model_label(arguments.get("model"))
        self._usage = {}
        self._capture = {}
        self._messages = {}
        messages = arguments.get("messages")
        if policy.capture_input and (type(messages) is list or type(messages) is tuple):
            with suppress(Exception):
                self._capture["input"] = [
                    _input_message(item) for item in _items(messages)
                ]

    @contextmanager
    def active(self, exhausted=None):
        if self._done:
            yield
            return
        try:
            token = _current_scope.set(self._scope)
            try:
                yield
            finally:
                _current_scope.reset(token)
        except BaseException as error:
            self.finish(
                None if exhausted and issubclass(type(error), exhausted) else error
            )
            raise

    def record(self, response, *, chunk=False):
        # The provider result belongs to the caller even if telemetry extraction fails.
        with suppress(Exception):
            model = _model_label(_field(response, "model"))
            if model is not None:
                self._model = model
            usage = _field(response, "usage")
            for source, target in (
                ("prompt_tokens", "input_tokens"),
                ("completion_tokens", "output_tokens"),
            ):
                count = _field(usage, source)
                if type(count) is int and 0 <= count <= _MAX_TOKENS:
                    self._usage[target] = count
        if self._policy.capture_output:
            with suppress(Exception):
                choices = _items(_field(response, "choices"))
                if chunk:
                    self._record_deltas(choices)
                else:
                    messages = (_field(choice, "message") for choice in choices)
                    self._capture["output"] = [
                        _message(_field(message, "role"), _field(message, "content"))
                        for message in messages
                    ]

    def _record_deltas(self, choices):
        for choice in choices:
            index = _field(choice, "index")
            if type(index) is not int or not 0 <= index < _MAX_ITEMS:
                continue
            delta = _field(choice, "delta")
            role = _role(_field(delta, "role"))
            content = _field(delta, "content")
            if role is not None:
                self._messages.setdefault(index, {})["role"] = role
            if type(content) is str and content:
                message = self._messages.setdefault(index, {})
                previous = message.get("content", "")
                remaining = _MAX_STRING_LENGTH + 1 - len(previous)
                message["content"] = previous + content[:remaining]

    def finish(self, error=None, *, early=False):
        with self._finish_lock:
            if self._done:
                return
            self._done = True
        self._closed_early = early
        # Let the SDK complete the scope, including its timing, events and error class.
        # Intercept its completed span only for v1 validation and capture before enqueue.
        self._scope._sink = self
        try:
            self._scope.__enter__()
            self._scope.__exit__(
                type(error) if error is not None else None, error, None
            )
        finally:
            self._scope._sink = self._sink
            self._capture.clear()
            self._messages.clear()

    def emit(self, span):
        if span["span_id"] != self._scope.span_id:
            self._sink.emit(span)
            return
        status = "cancelled" if self._closed_early else span["status"]
        if status != "success":
            self._capture.pop("output", None)
        elif self._messages:
            self._capture["output"] = self._stream_output()
        self._sink.emit(
            build_span(
                trace_id=span["trace_id"],
                span_id=span["span_id"],
                parent_span_id=span["parent_span_id"],
                name=span["name"],
                kind=span["kind"],
                status=status,
                started_at=span["started_at"],
                duration_ns=span["duration_ns"],
                diagnostics=self._diagnostics,
                policy=self._policy,
                provider=self._provider,
                model=self._model,
                error_class=span.get("error", {}).get("class"),
                events=[SpanEvent(**event) for event in span.get("events", ())],
                **self._usage,
                **self._capture,
                **self._adapter_metadata(),
            )
        )

    def _adapter_metadata(self):
        return {}

    def _stream_output(self):
        return [self._messages[index] for index in sorted(self._messages)]


class _Proxy:
    def __init__(self, wrapped):
        self._wrapped = wrapped

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


class _Stream(_Proxy):
    def __init__(self, stream, span):
        super().__init__(stream)
        self._manager = stream
        self._span = span
        self._iterator = None

    def __iter__(self):
        return self

    def __next__(self):
        with self._span.active(StopIteration):
            chunk = next(self._wrapped)
        if not self._span._done:
            self._span.record(chunk, chunk=True)
        return chunk

    def _close_stream(self):
        close = getattr(self._wrapped, "close", None)
        if close is None:
            close = getattr(getattr(self._wrapped, "response", None), "close", None)
        if close is None:
            close = getattr(self._iterator, "close", None)
        return close() if close is not None else None

    def close(self):
        with self._span.active():
            result = self._close_stream()
        self._span.finish(early=True)
        return result

    def __enter__(self):
        with self._span.active():
            enter = getattr(self._manager, "__enter__", None)
            if enter is not None:
                stream = enter()
                if stream is not self._wrapped:
                    self._iterator = None
                self._wrapped = stream
        return self

    def __exit__(self, exc_type, error, traceback):
        with self._span.active():
            exit_stream = getattr(self._manager, "__exit__", None)
            if exit_stream is None:
                self._close_stream()
                suppressed = None
            else:
                suppressed = exit_stream(exc_type, error, traceback)
        self._span.finish(error, early=error is None)
        return suppressed


class _AsyncStream(_Proxy):
    def __init__(self, stream, span):
        super().__init__(stream)
        self._manager = stream
        self._span = span
        self._iterator = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        with self._span.active(StopAsyncIteration):
            chunk = await anext(self._wrapped)
        if not self._span._done:
            self._span.record(chunk, chunk=True)
        return chunk

    async def _close_stream(self):
        close = getattr(self._wrapped, "close", None)
        if close is None:
            close = getattr(self._wrapped, "aclose", None)
        if close is None:
            close = getattr(getattr(self._wrapped, "response", None), "aclose", None)
        if close is None:
            close = getattr(self._iterator, "aclose", None)
        result = close() if close is not None else None
        return await result if isawaitable(result) else result

    async def close(self):
        with self._span.active():
            result = await self._close_stream()
        self._span.finish(early=True)
        return result

    async def aclose(self):
        return await self.close()

    async def __aenter__(self):
        with self._span.active():
            enter = getattr(self._manager, "__aenter__", None)
            if enter is not None:
                stream = await enter()
                if stream is not self._wrapped:
                    self._iterator = None
                self._wrapped = stream
        return self

    async def __aexit__(self, exc_type, error, traceback):
        with self._span.active():
            exit_stream = getattr(self._manager, "__aexit__", None)
            if exit_stream is None:
                await self._close_stream()
                suppressed = None
            else:
                suppressed = await exit_stream(exc_type, error, traceback)
        self._span.finish(error, early=error is None)
        return suppressed


def _instrument(
    create, policy, span_type=_ModelSpan, sync_stream=_Stream, async_stream=_AsyncStream
):
    diagnostics = CaptureDiagnostics()
    if iscoroutinefunction(unwrap(create)):

        @wraps(create)
        async def create_async(*args, **kwargs):
            span = span_type(policy, diagnostics, kwargs, args)
            with span.active():
                result = await create(*args, **kwargs)
            if kwargs.get("stream") is True:
                return async_stream(result, span)
            span.record(result)
            span.finish()
            return result

        return create_async

    @wraps(create)
    def create_sync(*args, **kwargs):
        span = span_type(policy, diagnostics, kwargs, args)
        with span.active():
            result = create(*args, **kwargs)
        if kwargs.get("stream") is True:
            return sync_stream(result, span)
        span.record(result)
        span.finish()
        return result

    return create_sync


class _OpenAIClient(_Proxy):
    def __init__(self, client, policy):
        super().__init__(client)
        self.chat = _Proxy(client.chat)
        self.chat.completions = _Proxy(client.chat.completions)
        self.chat.completions.create = _instrument(
            client.chat.completions.create, policy
        )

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


def wrap_openai(client, *, policy: CapturePolicy = _DEFAULT_POLICY):
    """Return an instrumented client view. Rewrapping keeps its original policy."""
    if isinstance(client, _OpenAIClient):
        return client
    if type(policy) is not CapturePolicy:
        raise TypeError("policy must be a CapturePolicy")
    return _OpenAIClient(client, policy)
