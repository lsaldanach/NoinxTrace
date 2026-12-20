"""Explicit callback handler for LangChain and LangGraph runs."""

from contextlib import suppress
from threading import Lock

from ..capture import CaptureDiagnostics
from ..context import _current_scope, _current_sink
from ..wrappers.openai import _input_message, _items
from ._common import (
    DEFAULT_POLICY,
    MISSING,
    PendingSpan,
    best_effort,
    field,
    label,
    usage_fields,
)

try:
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.messages import ToolMessage
except ModuleNotFoundError as error:
    if error.name not in (
        "langchain_core",
        "langchain_core.callbacks",
        "langchain_core.messages",
    ):
        raise
    raise ImportError("Install noinxtrace[langchain] to use this callback.") from error

_MAX_PENDING_RUNS = 1024


def _message(message):
    role = field(message, "type")
    if issubclass(type(message), ToolMessage) and message.status == "error":
        return {"role": "tool"}
    if role == "human":
        role = "user"
    elif role in ("ai", "AIMessageChunk"):
        role = "assistant"
    return _input_message({"role": role, "content": field(message, "content")})


def _generation_output(generation):
    message = field(generation, "message")
    return _message(message) if message is not None else field(generation, "text")


def _model_result(result, capture_output):
    generations = field(result, "generations")
    reported = field(field(result, "llm_output"), "token_usage")
    fields = usage_fields(reported, "prompt_tokens", "completion_tokens")
    # A single message's usage is unambiguous. Multiple choices can repeat totals.
    if type(generations) is list and len(generations) == 1:
        choices = generations[0]
        if type(choices) is list and len(choices) == 1:
            message = field(choices[0], "message")
            counts = usage_fields(
                field(message, "usage_metadata"), "input_tokens", "output_tokens"
            )
            fields = {**counts, **fields}
    if capture_output:
        fields["output"] = [
            [_generation_output(choice) for choice in _items(choices)]
            for choices in _items(generations)
        ]
    return fields


class LangChainCallback(BaseCallbackHandler):
    """Pass one instance in RunnableConfig callbacks to trace an invocation."""

    run_inline = True
    raise_error = False

    def __init__(self, *, policy=DEFAULT_POLICY):
        self._policy = policy
        self._diagnostics = CaptureDiagnostics()
        self._runs = {}
        self._lock = Lock()

    def _start(
        self, run_id, parent_run_id, name, kind, payload, value=MISSING, **metadata
    ):
        # Listing one handler twice makes the framework deliver every event
        # twice with the same arguments. Recognize that delivery by identity.
        scope = _current_scope.get()
        sink = scope._sink if scope is not None else _current_sink()
        token = (kind, parent_run_id, id(payload), id(scope), id(sink))
        with self._lock:
            existing = self._runs.get(run_id)
            if existing is not None:
                if type(existing) is not int and existing.token == token:
                    return
                # A caller can explicitly reuse a framework ID. Drop ambiguous
                # runs instead of attaching one invocation's output to another.
                self._runs[run_id] = existing + 1 if type(existing) is int else 2
                return
            if len(self._runs) >= _MAX_PENDING_RUNS:
                return
            parent = self._runs.get(parent_run_id)
            # A child of a dropped or untracked run must not become a root.
            if parent_run_id is not None and not isinstance(parent, PendingSpan):
                return
            if (
                parent is not None
                and scope is not None
                and (
                    parent.sink is not scope._sink or parent.trace_id != scope.trace_id
                )
            ):
                return
            span = PendingSpan(
                name, kind, self._policy, self._diagnostics, parent, **metadata
            )
            span.token = token
            if self._policy.capture_input and value is not MISSING:
                # A malformed payload can lose its capture without losing parentage.
                with suppress(Exception):
                    span.snapshot_input(value)
            self._runs[run_id] = span

    def _take(self, run_id):
        scope = _current_scope.get()
        with self._lock:
            run = self._runs.get(run_id)
            if type(run) is int:
                if run == 1:
                    del self._runs[run_id]
                else:
                    self._runs[run_id] = run - 1
                return None
            if (
                run is not None
                and scope is not None
                and (run.sink is not scope._sink or run.trace_id != scope.trace_id)
            ):
                return None
            return self._runs.pop(run_id, None)

    @best_effort
    def on_chain_start(
        self,
        serialized,
        inputs,
        *,
        run_id,
        parent_run_id=None,
        name=None,
        metadata=None,
        **kwargs,
    ):
        name = name if type(name) is str else field(serialized, "name")
        node = field(metadata, "langgraph_node")
        if type(node) is str and type(name) is str and name == node:
            kind, fallback = "agent", "langgraph.node"
        else:
            kind, fallback = "custom", "langchain.chain"
        self._start(
            run_id, parent_run_id, label(name) or fallback, kind, inputs, inputs
        )

    @best_effort
    def on_tool_start(
        self,
        serialized,
        input_str,
        *,
        run_id,
        parent_run_id=None,
        inputs=None,
        name=None,
        **kwargs,
    ):
        tool_name = label(name) or label(field(serialized, "name")) or "langchain.tool"
        # input_str can be a repr of structured arguments and bypass key masking.
        value = inputs if type(inputs) is dict else MISSING
        self._start(run_id, parent_run_id, tool_name, "tool", input_str, value)

    @best_effort
    def on_chat_model_start(
        self,
        serialized,
        messages,
        *,
        run_id,
        parent_run_id=None,
        metadata=None,
        **kwargs,
    ):
        value = MISSING
        if self._policy.capture_input:
            value = [
                [_message(message) for message in _items(batch)]
                for batch in _items(messages)
            ]
        self._start_model(run_id, parent_run_id, metadata, messages, value)

    @best_effort
    def on_llm_start(
        self,
        serialized,
        prompts,
        *,
        run_id,
        parent_run_id=None,
        metadata=None,
        **kwargs,
    ):
        self._start_model(run_id, parent_run_id, metadata, prompts, prompts)

    def _start_model(self, run_id, parent_run_id, metadata, payload, value):
        self._start(
            run_id,
            parent_run_id,
            "langchain.model",
            "model",
            payload,
            value,
            provider=label(field(metadata, "ls_provider"), limit=64) or "langchain",
            model=label(field(metadata, "ls_model_name")),
        )

    @best_effort
    def on_chain_end(self, outputs, *, run_id, **kwargs):
        span = self._take(run_id)
        if span is not None:
            fields = {"output": outputs} if self._policy.capture_output else {}
            span.finish(**fields)

    @best_effort
    def on_tool_end(self, output, *, run_id, **kwargs):
        span = self._take(run_id)
        if span is not None:
            fields = {}
            if issubclass(type(output), ToolMessage):
                if output.status == "error":
                    fields["failed"] = True
                elif self._policy.capture_output:
                    fields["output"] = _message(output)
            # Without a ToolMessage, a handled exception is indistinguishable
            # from a successful tool result in this hook. Leave it out of capture.
            span.finish(**fields)

    @best_effort
    def on_llm_end(self, response, *, run_id, **kwargs):
        span = self._take(run_id)
        if span is not None:
            span.finish(**_model_result(response, self._policy.capture_output))

    @best_effort
    def on_chain_error(self, error, *, run_id, **kwargs):
        span = self._take(run_id)
        if span is not None:
            span.finish(error=error, failed=True)

    on_tool_error = on_chain_error
    on_llm_error = on_chain_error
