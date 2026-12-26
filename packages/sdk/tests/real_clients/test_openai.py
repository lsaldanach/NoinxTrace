"""The adapter around the real OpenAI client, over HTTP on loopback."""

import asyncio

import pytest

from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.openai import wrap_openai

openai = pytest.importorskip("openai")

CANARY = "amber-orchid-canary"
NAME = "openai.chat.completions.create"
REQUESTED, REPORTED = "requested-model", "reported-model"
USAGE = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
MESSAGES = [{"role": "user", "content": f"Question {CANARY}"}]
CALL = {"model": REQUESTED, "messages": MESSAGES}
TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "lookup", "arguments": f'{{"q": "{CANARY}"}}'},
}


def completion(message=None, finish="stop"):
    message = message or {"role": "assistant", "content": f"Answer {CANARY}"}
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": REPORTED,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": USAGE,
    }


def chunk(delta=None, finish=None, **extra):
    choices = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": REPORTED,
        "choices": [] if "usage" in extra else choices,
        **extra,
    }


def stream_events(include_usage=False):
    events = [
        chunk({"role": "assistant", "content": "Answer "}),
        chunk({"content": CANARY}),
        chunk(finish="stop"),
    ]
    if include_usage:
        events.append(chunk(usage=USAGE))
    return events


def options(include_usage):
    extra = {"stream_options": {"include_usage": True}} if include_usage else {}
    return CALL | {"stream": True} | extra


def client(provider, cls=None):
    cls = cls or openai.OpenAI
    return cls(api_key="synthetic", base_url=provider.url + "/v1", max_retries=0)


def test_sync_create(provider, one_span):
    provider.json(completion())
    plain = client(provider).chat.completions.create(**CALL)
    result = wrap_openai(client(provider)).chat.completions.create(**CALL)

    assert type(result) is type(plain) and result == plain
    assert provider.requests[0] == provider.requests[1]
    one_span(NAME, usage=(7, 3), model=REPORTED)


def test_async_create(provider, one_span):
    provider.json(completion())

    async def run():
        async with client(provider, openai.AsyncOpenAI) as configured:
            wrapped = wrap_openai(configured)
            return await wrapped.chat.completions.create(**CALL)

    result = asyncio.run(run())

    assert type(result).__name__ == "ChatCompletion"
    assert result.choices[0].message.content == f"Answer {CANARY}"
    one_span(NAME, usage=(7, 3), model=REPORTED)


@pytest.mark.parametrize("include_usage", [False, True])
@pytest.mark.parametrize("managed", [False, True], ids=["iterated", "context"])
def test_sync_stream(provider, one_span, include_usage, managed):
    if include_usage and not hasattr(
        openai.types.chat, "ChatCompletionStreamOptionsParam"
    ):
        pytest.skip("this release has no stream_options")
    provider.events(stream_events(include_usage), done=True)
    plain = list(client(provider).chat.completions.create(**options(include_usage)))
    wrapped = wrap_openai(client(provider))

    stream = wrapped.chat.completions.create(**options(include_usage))
    if managed:
        with stream as entered:
            assert entered is stream
            chunks = list(entered)
    else:
        chunks = list(stream)

    assert chunks == plain
    assert stream.response.status_code == 200
    one_span(NAME, usage=(7, 3) if include_usage else None, model=REPORTED)


@pytest.mark.parametrize("include_usage", [False, True])
@pytest.mark.parametrize("managed", [False, True], ids=["iterated", "context"])
def test_async_stream(provider, one_span, include_usage, managed):
    if include_usage and not hasattr(
        openai.types.chat, "ChatCompletionStreamOptionsParam"
    ):
        pytest.skip("this release has no stream_options")
    provider.events(stream_events(include_usage), done=True)

    async def run():
        async with client(provider, openai.AsyncOpenAI) as configured:
            wrapped = wrap_openai(configured)
            stream = await wrapped.chat.completions.create(**options(include_usage))
            if managed:
                async with stream as entered:
                    assert entered is stream
                    return [item async for item in entered]
            return [item async for item in stream]

    chunks = asyncio.run(run())

    assert len(chunks) == len(stream_events(include_usage))
    assert {type(item).__name__ for item in chunks} == {"ChatCompletionChunk"}
    one_span(NAME, usage=(7, 3) if include_usage else None, model=REPORTED)


@pytest.mark.parametrize("how", ["close", "context"])
def test_sync_stream_closed_early(provider, one_span, how):
    provider.events(stream_events(), done=True)
    stream = wrap_openai(client(provider)).chat.completions.create(**options(False))

    if how == "close":
        next(stream)
        stream.close()
    else:
        with stream:
            next(stream)

    assert stream.response.is_closed
    one_span(NAME, "cancelled", model=REPORTED)


@pytest.mark.parametrize("how", ["close", "context"])
def test_async_stream_closed_early(provider, one_span, how):
    provider.events(stream_events(), done=True)

    async def run():
        async with client(provider, openai.AsyncOpenAI) as configured:
            wrapped = wrap_openai(configured)
            stream = await wrapped.chat.completions.create(**options(False))
            if how == "close":
                await anext(stream)
                await stream.close()
            else:
                async with stream:
                    await anext(stream)
            assert stream.response.is_closed

    asyncio.run(run())

    one_span(NAME, "cancelled", model=REPORTED)


def test_tool_calls(provider, one_span):
    reply = {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]}
    provider.json(completion(reply, "tool_calls"))

    result = wrap_openai(client(provider)).chat.completions.create(**CALL)

    message = result.model_dump()["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "lookup"
    one_span(NAME, usage=(7, 3), model=REPORTED)


def test_streamed_tool_calls(provider, one_span):
    provider.events(
        [
            chunk({"role": "assistant", "tool_calls": [{"index": 0, **TOOL_CALL}]}),
            chunk(finish="tool_calls"),
        ],
        done=True,
    )

    chunks = list(
        wrap_openai(client(provider)).chat.completions.create(**options(False))
    )

    delta = chunks[0].model_dump()["choices"][0]["delta"]
    assert delta["tool_calls"][0]["function"]["name"] == "lookup"
    one_span(NAME, model=REPORTED)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_api_error_status(provider, one_span, stream, asynchronous):
    error = {"message": f"Bad request {CANARY}", "type": "invalid_request_error"}
    provider.json({"error": error}, status=400)
    call = CALL | ({"stream": True} if stream else {})

    async def run():
        async with client(provider, openai.AsyncOpenAI) as configured:
            await wrap_openai(configured).chat.completions.create(**call)

    with pytest.raises(openai.BadRequestError) as caught:
        if asynchronous:
            asyncio.run(run())
        else:
            wrap_openai(client(provider)).chat.completions.create(**call)

    assert caught.value.status_code == 400
    span = one_span(NAME, "error", model=REQUESTED)
    assert span["error"] == {"class": "BadRequestError"}


@pytest.mark.parametrize("stream", [False, True])
def test_content_is_captured_only_on_request(provider, spans, stream):
    if stream:
        provider.events(stream_events(), done=True)
    else:
        provider.json(completion())
    policy = CapturePolicy(capture_input=True, capture_output=True)
    wrapped = wrap_openai(client(provider), policy=policy)

    result = wrapped.chat.completions.create(**CALL, stream=stream)
    if stream:
        list(result)

    (span,) = spans()
    assert f"Question {CANARY}" in str(span["input"])
    assert f"Answer {CANARY}" in str(span["output"])
