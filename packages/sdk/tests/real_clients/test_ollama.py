"""The adapter around the real Ollama client, over HTTP on loopback."""

import asyncio

import pytest

from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.ollama import wrap_ollama

ollama = pytest.importorskip("ollama")

CANARY = "amber-orchid-canary"
NAME = "ollama.chat"
REQUESTED, REPORTED = "requested-model", "reported-model"
CALL = {
    "model": REQUESTED,
    "messages": [{"role": "user", "content": f"Question {CANARY}"}],
}
TEXT = f"Answer {CANARY}"
TOOL = {"function": {"name": "lookup", "arguments": {"q": CANARY}}}
TOOL_POLICY = CapturePolicy(attribute_keys=("tool_call_count", "tool_names"))


def record(content="", done=False, **message):
    body = {
        "model": REPORTED,
        "created_at": "2026-01-01T00:00:00Z",
        "message": {"role": "assistant", "content": content, **message},
        "done": done,
    }
    if done:
        body |= {"done_reason": "stop", "prompt_eval_count": 7, "eval_count": 3}
    return body


def records():
    return [record("Answer "), record(CANARY), record(done=True)]


def read(response):
    """Releases before 0.4 return dicts, later ones response objects."""
    return response["message"]["content"]


@pytest.mark.parametrize("positional", [False, True], ids=["keywords", "positional"])
def test_sync_chat(provider, one_span, positional):
    provider.json(record(TEXT, done=True))
    plain = ollama.Client(host=provider.url).chat(**CALL)
    wrapped = wrap_ollama(ollama.Client(host=provider.url))

    if positional:
        result = wrapped.chat(CALL["model"], CALL["messages"])
    else:
        result = wrapped.chat(**CALL)

    assert type(result) is type(plain) and result == plain
    assert provider.requests[0] == provider.requests[1]
    one_span(NAME, usage=(7, 3), model=REPORTED)


def test_async_chat_with_tool_metadata(provider, one_span):
    provider.json(record(done=True, tool_calls=[TOOL]))

    async def run():
        wrapped = wrap_ollama(ollama.AsyncClient(host=provider.url), policy=TOOL_POLICY)
        return await wrapped.chat(**CALL)

    result = asyncio.run(run())

    assert read(result) == ""
    span = one_span(NAME, usage=(7, 3), model=REPORTED)
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["lookup"]}


def test_sync_stream(provider, one_span):
    provider.lines(records())
    plain = list(ollama.Client(host=provider.url).chat(**CALL, stream=True))
    wrapped = wrap_ollama(ollama.Client(host=provider.url))

    chunks = list(wrapped.chat(**CALL, stream=True))

    assert chunks == plain
    one_span(NAME, usage=(7, 3), model=REPORTED)


def test_async_stream(provider, one_span):
    provider.lines(records())

    async def run():
        wrapped = wrap_ollama(ollama.AsyncClient(host=provider.url))
        return [item async for item in await wrapped.chat(**CALL, stream=True)]

    chunks = asyncio.run(run())

    assert "".join(read(item) for item in chunks) == TEXT
    one_span(NAME, usage=(7, 3), model=REPORTED)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_stream_closed_early(provider, one_span, asynchronous):
    provider.lines(records())

    async def run():
        wrapped = wrap_ollama(ollama.AsyncClient(host=provider.url))
        stream = await wrapped.chat(**CALL, stream=True)
        await anext(stream)
        await stream.aclose()

    if asynchronous:
        asyncio.run(run())
    else:
        wrapped = wrap_ollama(ollama.Client(host=provider.url))
        stream = wrapped.chat(**CALL, stream=True)
        next(stream)
        stream.close()

    one_span(NAME, "cancelled", model=REPORTED)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_api_error_status(provider, one_span, stream, asynchronous):
    provider.json({"error": f"model not found {CANARY}"}, status=404)

    async def run():
        wrapped = wrap_ollama(ollama.AsyncClient(host=provider.url))
        result = await wrapped.chat(**CALL, stream=stream)
        if stream:
            await anext(result)

    with pytest.raises(ollama.ResponseError) as caught:
        if asynchronous:
            asyncio.run(run())
        else:
            wrapped = wrap_ollama(ollama.Client(host=provider.url))
            result = wrapped.chat(**CALL, stream=stream)
            if stream:
                next(result)

    assert caught.value.status_code == 404
    span = one_span(NAME, "error", model=REQUESTED)
    assert span["error"] == {"class": "ResponseError"}


@pytest.mark.parametrize("stream", [False, True])
def test_content_is_captured_only_on_request(provider, spans, stream):
    if stream:
        provider.lines(records())
    else:
        provider.json(record(TEXT, done=True))
    policy = CapturePolicy(capture_input=True, capture_output=True)
    wrapped = wrap_ollama(ollama.Client(host=provider.url), policy=policy)

    result = wrapped.chat(**CALL, stream=stream)
    if stream:
        list(result)

    (span,) = spans()
    assert f"Question {CANARY}" in str(span["input"])
    assert TEXT in str(span["output"])
