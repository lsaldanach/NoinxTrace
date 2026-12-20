"""Trace selected LiteLLM Chat Completions using per-call callbacks."""

from contextlib import contextmanager, suppress
from functools import cache
from importlib.util import find_spec
from threading import Lock

from ..capture import CaptureDiagnostics
from ..wrappers.openai import _input_message, _items, _message
from ._common import (
    DEFAULT_POLICY,
    PendingSpan,
    best_effort,
    field,
    label,
    usage_fields,
)

if find_spec("litellm") is None:
    raise ImportError("Install noinxtrace[litellm] to use this callback.")


class _Completion:
    def __init__(self, policy, diagnostics):
        super().__init__()
        self._span = PendingSpan("litellm.completion", "model", policy, diagnostics)
        self._lock = Lock()
        self._finished = False

    def _claim(self):
        with self._lock:
            if self._finished:
                return False
            self._finished = True
            return True

    @best_effort
    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        response = response_obj
        if field(kwargs, "stream") is True:
            complete = field(kwargs, "async_complete_streaming_response")
            if complete is None:
                complete = field(kwargs, "complete_streaming_response")
            if complete is None and field(response, "object") != "chat.completion":
                return
            if complete is not None:
                response = complete
        if not self._claim():
            return
        provider = label(field(kwargs, "custom_llm_provider"), limit=64) or "litellm"
        model = label(field(response, "model")) or label(field(kwargs, "model"))
        fields = usage_fields(
            field(response, "usage"), "prompt_tokens", "completion_tokens"
        )
        if self._span.policy.capture_input:
            messages = field(kwargs, "messages")
            if messages is None:
                messages = field(kwargs, "input")
            fields["input"] = [_input_message(item) for item in _items(messages)]
        if self._span.policy.capture_output:
            messages = (
                field(choice, "message")
                for choice in _items(field(response, "choices"))
            )
            fields["output"] = [
                _message(field(message, "role"), field(message, "content"))
                for message in messages
            ]
        self._span.finish(provider=provider, model=model, **fields)

    async def async_success(self, kwargs, response, start_time, end_time):
        self.log_success_event(kwargs, response, start_time, end_time)

    @best_effort
    def log_failure_event(self, kwargs, response_obj, start_time, end_time):
        error = field(kwargs, "exception")
        self.abort(error if issubclass(type(error), BaseException) else None)

    @best_effort
    def abort(self, error):
        if self._claim():
            self._span.finish(error=error, failed=True, provider="litellm")


@cache
def _completion_logger():
    # Load LiteLLM only when tracking a call. Its sync dispatcher runs logger
    # instances only when they subclass CustomLogger, unless a global function
    # logger has already been set up.
    from litellm.integrations.custom_logger import CustomLogger

    class CompletionLogger(_Completion, CustomLogger):
        pass

    return CompletionLogger


class LiteLLMCallback:
    """Create isolated callbacks for one completion at a time with track()."""

    def __init__(self, *, policy=DEFAULT_POLICY):
        self._policy = policy
        self._diagnostics = CaptureDiagnostics()

    @contextmanager
    def track(self):
        """Yield callback kwargs for a single completion or fully consumed stream."""
        completion = None
        with suppress(Exception):
            completion = _completion_logger()(self._policy, self._diagnostics)
        if completion is None:
            yield {}
            return
        try:
            yield {
                # LiteLLM keeps logger instances in the sync list, so the bound
                # coroutine method receives the async dispatch.
                "success_callback": [completion, completion.async_success],
                "failure_callback": [completion],
            }
        except BaseException as error:
            # Some LiteLLM versions skip failure hooks for task cancellation.
            completion.abort(error)
            raise
