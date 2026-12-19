import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from noinxtrace import init
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.ollama import wrap_ollama

_CAPTURE = CapturePolicy(
    capture_input=True,
    capture_output=True,
    attribute_keys=("tool_call_count", "tool_names"),
)
_MESSAGES = [{"role": "user", "content": "Forecast?"}]


@pytest.fixture
def replay():
    path = Path(__file__).parent / "fixtures" / "wrappers" / "ollama.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _as_objects(value):
    if type(value) is dict:
        return SimpleNamespace(
            **{key: _as_objects(item) for key, item in value.items()}
        )
    if type(value) is list:
        return [_as_objects(item) for item in value]
    return value


def _client(result, *, async_mode=False):
    def chat(*args, **kwargs):
        calls.append((args, kwargs))
        if issubclass(type(result), BaseException):
            raise result
        return result

    async def chat_async(*args, **kwargs):
        return chat(*args, **kwargs)

    calls = []
    return SimpleNamespace(chat=chat_async if async_mode else chat, calls=calls)


@pytest.mark.parametrize("async_mode", [False, True])
def test_chat_preserves_result_normalizes_usage_and_records_safe_tool_metadata(
    replay, async_mode, caplog
):
    sink = init()
    result = _as_objects(replay["response"]) if async_mode else replay["response"]
    original = _client(result, async_mode=async_mode)
    client = wrap_ollama(original, policy=_CAPTURE)
    assert wrap_ollama(client) is client
    kwargs = {"options": {"fixture_option": "fixture-ollama-option"}}

    wrapped_result = client.chat("requested", _MESSAGES, **kwargs)
    actual = asyncio.run(wrapped_result) if async_mode else wrapped_result

    assert actual is result
    assert original.calls == [(("requested", _MESSAGES), kwargs)]
    assert original.calls[0][0][1] is _MESSAGES
    (span,) = sink.spans
    assert span["name"] == "ollama.chat"
    assert span["provider"] == "ollama"
    assert span["model"] == "fixture-local:1"
    assert span["usage"] == {"input_tokens": 0, "output_tokens": 8}
    assert span["attributes"] == {"tool_call_count": 2, "tool_names": ["forecast"]}
    assert span["input"] == {"state": "captured", "value": _MESSAGES}
    assert span["output"] == {
        "state": "captured",
        "value": [{"role": "assistant", "content": "Forecast ready"}],
    }
    assert "fixture-ollama-" not in json.dumps(span) + caplog.text


def test_default_capture_drops_unknown_usage_without_reading_content_or_arguments():
    class Function:
        @property
        def name(self):
            pytest.fail("disabled tool name was read")

        @property
        def arguments(self):
            pytest.fail("tool arguments were read")

    class Message:
        tool_calls = (SimpleNamespace(function=Function()),)

        @property
        def content(self):
            pytest.fail("disabled output text was read")

    sink = init()
    result = SimpleNamespace(
        model="not a label", message=Message(), prompt_eval_count=True, eval_count=-1
    )
    original = _client(result)
    client = wrap_ollama(original)
    original.chat("requested", _MESSAGES)
    assert not sink.spans
    assert wrap_ollama(client, policy=_CAPTURE) is client
    client.chat(model="requested", messages=_MESSAGES)
    (span,) = sink.spans
    assert {"input", "output", "usage", "attributes"}.isdisjoint(span)
    assert span["model"] == "requested"
    count_only = CapturePolicy(attribute_keys=("tool_call_count",))
    wrap_ollama(original, policy=count_only).chat(model="requested", messages=_MESSAGES)
    assert sink.spans[-1]["attributes"] == {"tool_call_count": 1}


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_replay_ollama_chat_stream(replay, async_mode, partial):
    sink = init()
    closed = []
    chunks = _as_objects(replay["stream"]) if async_mode else replay["stream"]

    def generate():
        try:
            yield from chunks
        finally:
            closed.append(True)

    async def generate_async():
        try:
            for chunk in chunks:
                yield chunk
        finally:
            closed.append(True)

    raw = generate_async() if async_mode else generate()
    client = wrap_ollama(_client(raw, async_mode=async_mode), policy=_CAPTURE)

    async def consume_async():
        stream = await client.chat("requested", _MESSAGES, stream=True)
        assert not sink.spans
        if partial:
            actual = [await anext(stream) for _ in range(4)]
            await stream.aclose()
        else:
            async with stream:
                actual = [chunk async for chunk in stream]
        await stream.close()
        return actual

    if async_mode:
        actual = asyncio.run(consume_async())
    else:
        stream = client.chat("requested", _MESSAGES, stream=True)
        assert not sink.spans
        if partial:
            actual = [next(stream) for _ in range(4)]
            stream.close()
        else:
            with stream:
                actual = list(stream)
        stream.close()

    expected = chunks[:4] if partial else chunks
    assert all(left is right for left, right in zip(actual, expected, strict=True))
    assert closed == [True]
    (span,) = sink.spans
    assert span["status"] == ("cancelled" if partial else "success")
    assert span["attributes"] == {"tool_call_count": 2, "tool_names": ["forecast"]}
    assert "fixture-ollama-" not in json.dumps(span)
    if partial:
        assert {"output", "usage"}.isdisjoint(span)
    else:
        assert span["usage"] == {"input_tokens": 3, "output_tokens": 8}
        assert span["output"]["value"] == [
            {"role": "assistant", "content": "Forecast ready"}
        ]


def test_ollama_masks_multipart_input_and_text_split_across_chunks():
    sink = init()
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text}
                for text in ("prefix", "sk-", "synthetic-marker")
            ],
            "images": ["fixture-ollama-image"],
        },
    ]
    chunks = iter(
        {"message": {"role": "assistant", "content": piece}}
        for piece in ("Bearer syn", "thetic-marker")
    )
    client = wrap_ollama(_client(chunks), policy=_CAPTURE)
    list(client.chat("requested", messages, stream=True))
    (span,) = sink.spans
    assert span["input"]["value"] == [{"role": "user", "content": "[masked]"}]
    assert span["output"]["value"] == [{"role": "assistant", "content": "[masked]"}]
    assert "fixture-ollama-image" not in json.dumps(span)


def test_async_chat_task_cancellation_finishes_once():
    sink = init()

    async def run():
        waiting = asyncio.Event()

        async def generate():
            yield {"message": {"content": "partial"}}
            waiting.set()
            await asyncio.Event().wait()

        client = wrap_ollama(_client(generate(), async_mode=True), policy=_CAPTURE)
        stream = await client.chat("requested", _MESSAGES, stream=True)
        async with stream:
            await anext(stream)
            task = asyncio.create_task(anext(stream))
            await waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    (span,) = sink.spans
    assert span["status"] == "cancelled"
    assert span["error"] == {"class": "CancelledError"}
    assert "output" not in span


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
def test_chat_provider_error_is_reraised_unchanged(async_mode, streaming):
    class ProviderError(RuntimeError):
        @property
        def __class__(self):
            return StopAsyncIteration if async_mode else StopIteration

    sink = init()
    error = ProviderError("fixture-ollama-error")

    def generate():
        yield {"message": {"content": "partial"}}
        raise error

    async def generate_async():
        yield {"message": {"content": "partial"}}
        raise error

    if streaming:
        result = generate_async() if async_mode else generate()
    else:
        result = error
    client = wrap_ollama(_client(result, async_mode=async_mode))

    async def run():
        stream = await client.chat("requested", stream=streaming)
        async for _ in stream:
            pass

    with pytest.raises(ProviderError) as raised:
        if async_mode:
            asyncio.run(run())
        else:
            stream = client.chat("requested", stream=streaming)
            list(stream)
    assert raised.value is error
    (span,) = sink.spans
    assert span["status"] == "error"
    assert span["error"] == {"class": "ProviderError"}
    assert "fixture-ollama-error" not in json.dumps(span)
