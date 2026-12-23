"""Instrument Ollama chat clients without importing the provider SDK."""

from contextlib import suppress

from ..capture import _MAX_ITEMS, CapturePolicy
from ._common import _append_text, _multipart_text, _ProviderSpan
from .openai import (
    _DEFAULT_POLICY,
    _field,
    _instrument,
    _items,
    _message,
    _Proxy,
)


class _OllamaSpan(_ProviderSpan):
    _name = "ollama.chat"
    _provider = "ollama"

    def __init__(self, policy, diagnostics, arguments, positional=()):
        request = dict(zip(("model", "messages"), positional[:2], strict=False))
        for field in ("model", "messages"):
            if field in arguments:
                request[field] = arguments[field]
        super().__init__(policy, diagnostics, request)
        self._unindexed_calls = 0

    def _project_input(self, message):
        content = _field(message, "content")
        if type(content) in (list, tuple):
            content = _multipart_text(content)
        return _message(_field(message, "role"), content)

    def record(self, response, *, chunk=False):
        with suppress(Exception):
            self._update_metadata(
                _field(response, "model"), response, "prompt_eval_count", "eval_count"
            )
        if not (self._track_tools or self._policy.capture_output):
            return
        with suppress(Exception):
            message = _field(response, "message")
            if self._track_tools:
                self._record_tools(_field(message, "tool_calls"), chunk)
            if self._policy.capture_output and message is not None:
                role = _field(message, "role")
                content = _field(message, "content")
                if chunk:
                    self._record_delta(role, content)
                else:
                    self._capture["output"] = [_message(role, content)]

    def _record_tools(self, calls, chunk):
        for call in _items(calls)[:_MAX_ITEMS]:
            function = _field(call, "function")
            if function is None:
                continue
            index = _field(function, "index") if chunk else None
            if type(index) is int and 0 <= index < 2**31:
                key = ("index", index)
            else:
                if self._unindexed_calls >= _MAX_ITEMS:
                    continue
                key = ("occurrence", self._unindexed_calls)
                self._unindexed_calls += 1
            self._record_tool(key, function)

    def _record_delta(self, role, content):
        message = self._messages.setdefault(0, {})
        message.update(_message(role, None))
        if type(content) is str:
            message["content"] = _append_text(message.get("content", ""), content)


class _OllamaClient(_Proxy):
    def __init__(self, client, policy):
        super().__init__(client)
        self.chat = _instrument(client.chat, policy, _OllamaSpan)


def wrap_ollama(client, *, policy: CapturePolicy = _DEFAULT_POLICY):
    """Return an instrumented Ollama client view."""
    if isinstance(client, _OllamaClient):
        return client
    if type(policy) is not CapturePolicy:
        raise TypeError("policy must be a CapturePolicy")
    return _OllamaClient(client, policy)
