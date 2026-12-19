import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from noinxtrace import init, log_event, observe
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.anthropic import wrap_anthropic

_CAPTURE = CapturePolicy(
    capture_input=True,
    capture_output=True,
    attribute_keys=("tool_call_count", "tool_names"),
)
_ARGS = {"model": "requested", "messages": [{"role": "user", "content": "Forecast?"}]}
_OUTPUT = {
    "state": "captured",
    "value": [{"role": "assistant", "content": "Forecast ready"}],
}


@pytest.fixture
def replay():
    path = Path(__file__).parent / "fixtures" / "wrappers" / "anthropic.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _as_objects(value):
    if type(value) is dict:
        return SimpleNamespace(
            **{key: _as_objects(item) for key, item in value.items()}
        )
    if type(value) is list:
        return [_as_objects(item) for item in value]
    return value


def _client(result, *, async_mode=False, manager=None):
    def create(**kwargs):
        calls.append(kwargs)
        if issubclass(type(result), BaseException):
            raise result
        return result

    async def create_async(**kwargs):
        return create(**kwargs)

    calls = []
    messages = SimpleNamespace(
        create=create_async if async_mode else create, calls=calls
    )
    if manager is not None:
        messages.stream = lambda **kwargs: manager
    return SimpleNamespace(messages=messages)


class _Stream:
    def __init__(self, events):
        self.events = iter(events)

    def __iter__(self):
        return self.events


class _AsyncStream(_Stream):
    async def __aiter__(self):
        for event in self.events:
            yield event


class _Manager:
    def __init__(self, stream):
        self.stream = stream
        self.exits = []

    def __enter__(self):
        return self.stream

    def __exit__(self, *exc):
        self.exits.append(exc)


class _AsyncManager(_Manager):
    async def __aenter__(self):
        return self.stream

    async def __aexit__(self, *exc):
        self.exits.append(exc)


@pytest.mark.parametrize("async_mode", [False, True])
def test_create_preserves_result_normalizes_usage_and_records_safe_tool_metadata(
    replay, async_mode, caplog
):
    sink = init()
    result = _as_objects(replay["response"]) if async_mode else replay["response"]
    original = _client(result, async_mode=async_mode)
    client = wrap_anthropic(original, policy=_CAPTURE)
    assert wrap_anthropic(client) is client

    kwargs = {**_ARGS, "extra_headers": {"Authorization": "fixture-anthropic-request"}}
    if async_mode:
        actual = asyncio.run(client.messages.create(**kwargs))
    else:
        actual = client.messages.create(**kwargs)

    assert actual is result
    assert original.messages.calls == [kwargs]
    assert original.messages.calls[0]["messages"] is _ARGS["messages"]
    (span,) = sink.spans
    assert span["name"] == "anthropic.messages.create"
    assert span["provider"] == "anthropic"
    assert span["model"] == "fixture-claude"
    assert span["usage"] == {"input_tokens": 0, "output_tokens": 8}
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["forecast"]}
    assert span["input"] == {"state": "captured", "value": _ARGS["messages"]}
    assert span["output"] == _OUTPUT
    assert "fixture-anthropic-" not in json.dumps(span) + caplog.text


def test_default_capture_drops_unknown_usage_and_does_not_read_content_or_arguments():
    class Tool:
        type = "tool_use"

        @property
        def name(self):
            pytest.fail("disabled tool name was read")

        @property
        def input(self):
            pytest.fail("tool input was read")

    class Text:
        type = "text"

        @property
        def text(self):
            pytest.fail("disabled output text was read")

    sink = init()
    result = SimpleNamespace(
        usage={"input_tokens": True, "output_tokens": 2**31}, content=[Tool(), Text()]
    )
    original = _client(result)
    client = wrap_anthropic(original)
    original.messages.create(**_ARGS)
    assert not sink.spans
    assert wrap_anthropic(client, policy=_CAPTURE) is client
    client.messages.create(**_ARGS)
    (span,) = sink.spans
    assert {"input", "output", "usage", "attributes"}.isdisjoint(span)
    count_only = CapturePolicy(attribute_keys=("tool_call_count",))
    wrap_anthropic(original, policy=count_only).messages.create(**_ARGS)
    assert sink.spans[-1]["attributes"] == {"tool_call_count": 1}


def test_tool_names_opt_in_omits_credential_like_labels(replay):
    sink = init()
    response = replay["response"]
    response["content"][1]["name"] = "sk-fixture-name"
    policy = CapturePolicy(attribute_keys=("tool_names",))
    wrap_anthropic(_client(response), policy=policy).messages.create(**_ARGS)
    (span,) = sink.spans
    assert "attributes" not in span


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("manager_mode", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_replay_anthropic_event_stream(replay, async_mode, manager_mode, partial):
    sink = init()
    events = _as_objects(replay["stream"]) if async_mode else replay["stream"]
    raw = (_AsyncStream if async_mode else _Stream)(events)
    manager = (_AsyncManager if async_mode else _Manager)(raw) if manager_mode else None
    client = wrap_anthropic(
        _client(raw, async_mode=async_mode, manager=manager), policy=_CAPTURE
    )

    async def consume_async():
        if manager_mode:
            context = client.messages.stream(**_ARGS)
        else:
            context = await client.messages.create(**_ARGS, stream=True)
        async with context as stream:
            assert not sink.spans
            if partial:
                chunks = [await anext(stream) for _ in range(5)]
            else:
                chunks = [chunk async for chunk in stream]
        await stream.aclose()
        return chunks

    if async_mode:
        actual = asyncio.run(consume_async())
    else:
        context = (
            client.messages.stream(**_ARGS)
            if manager_mode
            else client.messages.create(**_ARGS, stream=True)
        )
        with context as stream:
            assert not sink.spans
            actual = [next(stream) for _ in range(5)] if partial else list(stream)
        stream.close()

    expected = events[:5] if partial else events
    assert all(left is right for left, right in zip(actual, expected, strict=True))
    if manager_mode:
        assert manager.exits == [(None, None, None)]
    (span,) = sink.spans
    assert span["name"] == (
        "anthropic.messages.stream" if manager_mode else "anthropic.messages.create"
    )
    assert span["status"] == ("cancelled" if partial else "success")
    assert span["usage"] == {"input_tokens": 3, "output_tokens": 1 if partial else 8}
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["forecast"]}
    assert span.get("output") == (None if partial else _OUTPUT)
    assert "fixture-anthropic-" not in json.dumps(span)


@pytest.mark.parametrize("async_mode", [False, True])
def test_close_falls_back_to_the_distinct_native_iterator(async_mode):
    sink = init()
    closed = []
    event = {"type": "ping"}

    class IteratorOnly:
        def __iter__(self):
            try:
                yield event
            finally:
                closed.append(True)

    class AsyncIteratorOnly:
        async def __aiter__(self):
            try:
                yield event
            finally:
                closed.append(True)

    raw = AsyncIteratorOnly() if async_mode else IteratorOnly()
    client = wrap_anthropic(_client(raw, async_mode=async_mode))

    async def consume_async():
        stream = await client.messages.create(**_ARGS, stream=True)
        assert await anext(stream) is event
        await stream.aclose()
        assert closed == [True]

    if async_mode:
        asyncio.run(consume_async())
    else:
        stream = client.messages.create(**_ARGS, stream=True)
        assert next(stream) is event
        stream.close()
        assert closed == [True]
    (span,) = sink.spans
    assert span["status"] == "cancelled"


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize(
    "helper", ["text_stream", "get_final_message", "get_final_text", "until_done"]
)
def test_messages_stream_helpers_finish_using_provider_snapshot(
    replay, async_mode, helper
):
    sink = init()
    response = replay["response"]

    class RichStream:
        current_message_snapshot = response
        text_stream = iter(("Fore", "cast ready"))

        def get_final_message(self):
            return response

        def get_final_text(self):
            return "Forecast ready"

        def until_done(self):
            return None

    class AsyncRichStream(RichStream):
        @property
        async def text_stream(self):
            yield "Fore"
            yield "cast ready"

        async def get_final_message(self):
            return super().get_final_message()

        async def get_final_text(self):
            return super().get_final_text()

        async def until_done(self):
            return super().until_done()

    manager = _AsyncManager(AsyncRichStream()) if async_mode else _Manager(RichStream())
    client = wrap_anthropic(
        _client(None, async_mode=async_mode, manager=manager), policy=_CAPTURE
    )

    async def consume_async():
        async with client.messages.stream(**_ARGS) as stream:
            if helper == "text_stream":
                result = [part async for part in stream.text_stream]
            else:
                result = await getattr(stream, helper)()
            assert len(sink.spans) == 1
            return result

    if async_mode:
        result = asyncio.run(consume_async())
    else:
        with client.messages.stream(**_ARGS) as stream:
            result = (
                list(stream.text_stream)
                if helper == "text_stream"
                else getattr(stream, helper)()
            )
            assert len(sink.spans) == 1
    if helper == "get_final_message":
        assert result is response
    else:
        assert (
            result
            == {
                "text_stream": ["Fore", "cast ready"],
                "get_final_text": "Forecast ready",
                "until_done": None,
            }[helper]
        )
    (span,) = sink.spans
    assert span["status"] == "success"
    assert span["output"] == _OUTPUT
    assert span["usage"] == {"input_tokens": 0, "output_tokens": 8}
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["forecast"]}


def test_multipart_capture_masks_credentials_across_anthropic_blocks():
    blocks = [
        {"type": "text", "text": "prefix"},
        {"type": "text", "text": "sk-"},
        {"type": "text", "text": "synthetic-marker"},
    ]
    sink = init()
    events = [
        {"type": "content_block_start", "index": index, "content_block": block}
        for index, block in enumerate(blocks)
    ]
    client = wrap_anthropic(_client(_Stream(events)), policy=_CAPTURE)
    list(
        client.messages.create(
            model="requested",
            messages=[{"role": "user", "content": blocks}],
            stream=True,
        )
    )
    (span,) = sink.spans
    assert span["input"]["value"] == [{"role": "user", "content": "[masked]"}]
    assert span["output"]["value"] == [{"role": "assistant", "content": "[masked]"}]


def test_async_manager_cancellation_preserves_parent_and_provider_events(replay):
    sink = init()

    async def run():
        waiting = asyncio.Event()

        class Pending:
            async def __aiter__(self):
                yield replay["stream"][0]
                log_event("provider-wait")
                waiting.set()
                await asyncio.Event().wait()

        manager = _AsyncManager(Pending())
        client = wrap_anthropic(
            _client(None, async_mode=True, manager=manager), policy=_CAPTURE
        )

        @observe("parent")
        async def parent():
            async with client.messages.stream(**_ARGS) as stream:
                assert await anext(stream) is replay["stream"][0]
                log_event("caller-event")
                task = asyncio.create_task(anext(stream))
                await waiting.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        await parent()
        assert manager.exits == [(None, None, None)]

    asyncio.run(run())
    span, parent = sink.spans
    assert span["status"] == "cancelled"
    assert span["error"] == {"class": "CancelledError"}
    assert span["parent_span_id"] == parent["span_id"]
    assert span["trace_id"] == parent["trace_id"]
    assert [event["name"] for event in span["events"]] == ["provider-wait"]
    assert [event["name"] for event in parent["events"]] == ["caller-event"]
    assert "output" not in span


@pytest.mark.parametrize("stage", ["create", "enter", "iterate", "cleanup"])
def test_provider_exception_is_reraised_unchanged(stage):
    class ProviderError(RuntimeError):
        @property
        def __class__(self):
            return StopIteration

    sink = init()
    error = ProviderError("fixture-anthropic-error")

    class BrokenStream:
        def __iter__(self):
            raise error

    class BrokenManager(_Manager):
        def __enter__(self):
            if stage == "enter":
                raise error
            return super().__enter__()

        def __exit__(self, *exc):
            if stage == "cleanup":
                raise error
            return super().__exit__(*exc)

    manager = BrokenManager(BrokenStream())
    client = wrap_anthropic(_client(error, manager=manager))
    with pytest.raises(ProviderError) as raised:
        if stage == "create":
            client.messages.create(**_ARGS)
        else:
            with client.messages.stream(**_ARGS) as stream:
                if stage == "iterate":
                    next(stream)
    assert raised.value is error
    (span,) = sink.spans
    assert span["status"] == "error"
    assert span["error"] == {"class": "ProviderError"}
    assert "fixture-anthropic-error" not in json.dumps(span)
