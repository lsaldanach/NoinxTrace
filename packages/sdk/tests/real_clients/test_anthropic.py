"""The adapter around the real Anthropic client, over HTTP on loopback."""

import asyncio

import pytest

from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.anthropic import wrap_anthropic

anthropic = pytest.importorskip("anthropic")

CANARY = "amber-orchid-canary"
CREATE, STREAM = "anthropic.messages.create", "anthropic.messages.stream"
REQUESTED, REPORTED = "requested-model", "reported-model"
CALL = {
    "model": REQUESTED,
    "max_tokens": 64,
    "messages": [{"role": "user", "content": f"Question {CANARY}"}],
}
TOOL = {"type": "tool_use", "id": "toolu_1", "name": "lookup"}
TEXT = f"Answer {CANARY}"
TOOL_POLICY = CapturePolicy(attribute_keys=("tool_call_count", "tool_names"))


def message(content, stop="end_turn", output=3):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": REPORTED,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 7, "output_tokens": output},
    }


def reply():
    return message([{"type": "text", "text": TEXT}])


def events():
    start = message([], stop=None, output=1)

    def event(kind, **fields):
        return kind, {"type": kind, **fields}

    def block(index, content, delta):
        return [
            event("content_block_start", index=index, content_block=content),
            event("content_block_delta", index=index, delta=delta),
            event("content_block_stop", index=index),
        ]

    return [
        event("message_start", message=start),
        *block(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": TEXT}),
        *block(
            1,
            TOOL | {"input": {}},
            {"type": "input_json_delta", "partial_json": f'{{"q": "{CANARY}"}}'},
        ),
        event(
            "message_delta",
            delta={"stop_reason": "tool_use", "stop_sequence": None},
            usage={"output_tokens": 3},
        ),
        event("message_stop"),
    ]


def client(provider, cls=None):
    cls = cls or anthropic.Anthropic
    return cls(api_key="synthetic", base_url=provider.url, max_retries=0)


def test_sync_create(provider, one_span):
    provider.json(reply())
    plain = client(provider).messages.create(**CALL)
    result = wrap_anthropic(client(provider)).messages.create(**CALL)

    assert type(result) is type(plain) and result == plain
    assert provider.requests[0] == provider.requests[1]
    one_span(CREATE, usage=(7, 3), model=REPORTED)


def test_async_create_with_tool_metadata(provider, one_span):
    content = [TOOL | {"input": {"q": CANARY}}]
    provider.json(message(content, "tool_use"))

    async def run():
        async with client(provider, anthropic.AsyncAnthropic) as configured:
            wrapped = wrap_anthropic(configured, policy=TOOL_POLICY)
            return await wrapped.messages.create(**CALL)

    result = asyncio.run(run())

    assert result.content[0].name == "lookup"
    span = one_span(CREATE, usage=(7, 3), model=REPORTED)
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["lookup"]}


@pytest.mark.parametrize("managed", [False, True], ids=["iterated", "context"])
def test_sync_create_stream(provider, one_span, managed):
    provider.events(events())
    plain = list(client(provider).messages.create(**CALL, stream=True))
    wrapped = wrap_anthropic(client(provider), policy=TOOL_POLICY)

    stream = wrapped.messages.create(**CALL, stream=True)
    if managed:
        with stream as entered:
            assert entered is stream
            received = list(entered)
    else:
        received = list(stream)

    assert received == plain
    span = one_span(CREATE, usage=(7, 3), model=REPORTED)
    assert span["attributes"] == {"tool_call_count": 1, "tool_names": ["lookup"]}


@pytest.mark.parametrize("managed", [False, True], ids=["iterated", "context"])
def test_async_create_stream(provider, one_span, managed):
    provider.events(events())

    async def run():
        async with client(provider, anthropic.AsyncAnthropic) as configured:
            wrapped = wrap_anthropic(configured)
            stream = await wrapped.messages.create(**CALL, stream=True)
            if managed:
                async with stream as entered:
                    return [item async for item in entered]
            return [item async for item in stream]

    received = asyncio.run(run())

    assert received[0].type == "message_start"
    assert received[-1].type == "message_stop"
    one_span(CREATE, usage=(7, 3), model=REPORTED)


@pytest.mark.parametrize("how", ["close", "context"])
def test_create_stream_closed_early(provider, one_span, how):
    provider.events(events())
    stream = wrap_anthropic(client(provider)).messages.create(**CALL, stream=True)

    if how == "close":
        next(stream)
        stream.close()
    else:
        with stream:
            next(stream)

    assert stream.response.is_closed
    one_span(CREATE, "cancelled", usage=(7, 1), model=REPORTED)


HELPERS = ["events", "text_stream", "final_message", "final_text", "until_done"]


@pytest.mark.parametrize("helper", HELPERS)
def test_sync_message_stream(provider, one_span, helper):
    provider.events(events())
    wrapped = wrap_anthropic(client(provider))

    with wrapped.messages.stream(**CALL) as stream:
        if helper == "events":
            assert list(stream)[-1].type == "message_stop"
            assert stream.current_message_snapshot.model == REPORTED
            assert stream.response.status_code == 200
        elif helper == "text_stream":
            assert "".join(stream.text_stream) == TEXT
        elif helper == "final_message":
            assert stream.get_final_message().content[1].name == "lookup"
        elif helper == "final_text":
            assert stream.get_final_text() == TEXT
        else:
            stream.until_done()

    one_span(STREAM, usage=(7, 3), model=REPORTED)


@pytest.mark.parametrize("helper", HELPERS)
def test_async_message_stream(provider, one_span, helper):
    provider.events(events())

    async def run():
        async with client(provider, anthropic.AsyncAnthropic) as configured:
            wrapped = wrap_anthropic(configured)
            async with wrapped.messages.stream(**CALL) as stream:
                if helper == "events":
                    received = [item async for item in stream]
                    assert received[-1].type == "message_stop"
                elif helper == "text_stream":
                    pieces = [piece async for piece in stream.text_stream]
                    assert "".join(pieces) == TEXT
                elif helper == "final_message":
                    final = await stream.get_final_message()
                    assert final.content[1].name == "lookup"
                elif helper == "final_text":
                    assert await stream.get_final_text() == TEXT
                else:
                    await stream.until_done()

    asyncio.run(run())

    one_span(STREAM, usage=(7, 3), model=REPORTED)


def test_message_stream_left_early(provider, one_span):
    provider.events(events())
    with wrap_anthropic(client(provider)).messages.stream(**CALL) as stream:
        next(iter(stream))

    one_span(STREAM, "cancelled", usage=(7, 1), model=REPORTED)


@pytest.mark.parametrize("call", ["create", "create_stream", "stream"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_api_error_status(provider, one_span, call, asynchronous):
    error = {"type": "invalid_request_error", "message": f"Bad request {CANARY}"}
    provider.json({"type": "error", "error": error}, status=400)

    def sync():
        wrapped = wrap_anthropic(client(provider))
        if call == "stream":
            with wrapped.messages.stream(**CALL):
                pass
        else:
            wrapped.messages.create(**CALL, stream=call == "create_stream")

    async def run():
        async with client(provider, anthropic.AsyncAnthropic) as configured:
            wrapped = wrap_anthropic(configured)
            if call == "stream":
                async with wrapped.messages.stream(**CALL):
                    pass
            else:
                await wrapped.messages.create(**CALL, stream=call == "create_stream")

    with pytest.raises(anthropic.BadRequestError):
        asyncio.run(run()) if asynchronous else sync()

    name = STREAM if call == "stream" else CREATE
    span = one_span(name, "error", model=REQUESTED)
    assert span["error"] == {"class": "BadRequestError"}


@pytest.mark.parametrize("call", ["create", "create_stream", "stream"])
def test_content_is_captured_only_on_request(provider, spans, call):
    if call == "create":
        provider.json(reply())
    else:
        provider.events(events())
    policy = CapturePolicy(capture_input=True, capture_output=True)
    wrapped = wrap_anthropic(client(provider), policy=policy)

    if call == "stream":
        with wrapped.messages.stream(**CALL) as stream:
            stream.until_done()
    else:
        result = wrapped.messages.create(**CALL, stream=call == "create_stream")
        if call == "create_stream":
            list(result)

    (span,) = spans()
    assert f"Question {CANARY}" in str(span["input"])
    assert TEXT in str(span["output"])
