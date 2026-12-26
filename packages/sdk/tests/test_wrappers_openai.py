import asyncio
import json
import runpy
import sys
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

from noinxtrace import init, log_event, observe
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.openai import wrap_openai

_CAPTURE = CapturePolicy(version=7, capture_input=True, capture_output=True)
_MESSAGES = [{"role": "user", "content": "Hello"}]
_ARGS = {"model": "requested-model", "messages": _MESSAGES}


def _response(*, usage=None, content="Hi there"):
    return SimpleNamespace(
        model="reported-model",
        usage=usage,
        choices=[
            SimpleNamespace(message=SimpleNamespace(role="assistant", content=content))
        ],
    )


def _chunk(*choices, usage=None):
    return SimpleNamespace(model="stream-model", choices=list(choices), usage=usage)


def _choice(index, content, role=None):
    return SimpleNamespace(
        index=index, delta=SimpleNamespace(content=content, role=role)
    )


class _Completions:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _forwarding_decorator(fn):
    @wraps(fn)
    def forward(*args, **kwargs):
        return fn(*args, **kwargs)

    return forward


class _AsyncCompletions(_Completions):
    @_forwarding_decorator
    async def create(self, **kwargs):
        await asyncio.sleep(0)
        return super().create(**kwargs)


class _Client:
    def __init__(self, result, async_mode=False):
        resource = _AsyncCompletions if async_mode else _Completions
        self.chat = SimpleNamespace(completions=resource(result))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True


class _Stream:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.close_calls = 0
        self.enter_calls = 0
        self.exit_args = []
        self.close_error = None

    def __iter__(self):
        return self

    def __next__(self):
        value = next(self.chunks)
        if isinstance(value, BaseException):
            raise value
        return value

    def close(self):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error

    def __enter__(self):
        self.enter_calls += 1
        return self

    def __exit__(self, *args):
        self.exit_args.append(args)
        self.close()


class _AsyncStream(_Stream):
    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self):
        super().close()

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *args):
        self.exit_args.append(args)
        await self.close()


@pytest.mark.parametrize("async_mode", [False, True])
def test_success_preserves_client_result_and_reported_usage(async_mode):
    sink = init()
    response = _response(usage=SimpleNamespace(prompt_tokens=4, completion_tokens=0))
    original = _Client(response, async_mode)
    client = wrap_openai(original, policy=_CAPTURE)

    async def run_async():
        async with client as entered:
            assert entered is client
            return await entered.chat.completions.create(**_ARGS)

    if async_mode:
        result = asyncio.run(run_async())
    else:
        with client as entered:
            assert entered is client
            result = entered.chat.completions.create(**_ARGS)

    assert result is response
    assert original.closed
    assert original.chat.completions.calls == [_ARGS]
    assert original.chat.completions.calls[0]["messages"] is _MESSAGES
    (span,) = sink.spans
    assert span["name"] == "openai.chat.completions.create"
    assert span["kind"] == "model"
    assert span["provider"] == "openai"
    assert span["model"] == "reported-model"
    assert span["status"] == "success"
    assert span["usage"] == {"input_tokens": 4, "output_tokens": 0}
    assert span["capture_policy_version"] == 7
    assert span["input"] == {"state": "captured", "value": _MESSAGES}
    assert span["output"] == {
        "state": "captured",
        "value": [{"role": "assistant", "content": "Hi there"}],
    }


def test_wrap_is_idempotent_and_original_stays_uninstrumented():
    sink = init()
    original = _Client(_response())
    client = wrap_openai(original)
    assert wrap_openai(client, policy=_CAPTURE) is client
    original.chat.completions.create(**_ARGS)
    assert sink.spans == []
    client.chat.completions.create(**_ARGS)
    (span,) = sink.spans
    assert {"input", "output", "usage"}.isdisjoint(span)


@pytest.mark.parametrize("count", [None, True, -1, 2**31, "8"])
def test_invalid_or_unknown_usage_stays_absent(count):
    sink = init()
    response = _response(usage={"prompt_tokens": count, "completion_tokens": 2})
    response.model = "https://example.test/unsafe-label"
    client = wrap_openai(_Client(response))
    client.chat.completions.create(**_ARGS)
    (span,) = sink.spans
    assert span["model"] == "requested-model"
    assert span["usage"] == {"output_tokens": 2}


@pytest.mark.parametrize("input_enabled", [False, True])
def test_capture_fields_are_independent_and_unused_content_is_not_read(input_enabled):
    class Result:
        @property
        def choices(self):
            if input_enabled:
                pytest.fail("adapter read output without opt-in")
            return [_response().choices[0]]

    class Message:
        @property
        def role(self):
            pytest.fail("adapter inspected an unsupported request object")

    sink = init()
    policy = CapturePolicy(
        capture_input=input_enabled, capture_output=not input_enabled
    )
    client = wrap_openai(_Client(Result()), policy=policy)
    client.chat.completions.create(model="test-model", messages=[*_MESSAGES, Message()])
    (span,) = sink.spans
    assert ("input" in span) is input_enabled
    assert ("output" in span) is not input_enabled


@pytest.mark.parametrize("async_mode", [False, True])
def test_stream_success_preserves_chunks_and_captures_terminal_usage(async_mode):
    sink = init()
    chunks = [
        _chunk(_choice(1, "Other", "assistant"), _choice(0, "Hel", "assistant")),
        _chunk(_choice(0, "lo")),
        _chunk(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2)),
    ]
    raw = (_AsyncStream if async_mode else _Stream)(chunks)
    client = wrap_openai(_Client(raw, async_mode), policy=_CAPTURE)

    async def run_async():
        stream = await client.chat.completions.create(**_ARGS, stream=True)
        assert not sink.spans
        async with stream:
            return [chunk async for chunk in stream]

    if async_mode:
        actual = asyncio.run(run_async())
    else:
        stream = client.chat.completions.create(**_ARGS, stream=True)
        assert not sink.spans
        with stream:
            actual = list(stream)

    assert len(actual) == len(chunks)
    assert all(result is chunk for result, chunk in zip(actual, chunks, strict=True))
    assert raw.enter_calls == raw.close_calls == 1
    assert raw.exit_args == [(None, None, None)]
    (span,) = sink.spans
    assert span["status"] == "success"
    assert span["model"] == "stream-model"
    assert span["usage"] == {"input_tokens": 3, "output_tokens": 2}
    assert span["output"]["value"] == [
        {"role": "assistant", "content": "Hello"},
        {"role": "assistant", "content": "Other"},
    ]


@pytest.mark.parametrize("mode", ["close", "context", "async-close", "async-context"])
def test_early_stream_close_is_cancelled_once(mode):
    sink = init()
    async_mode = mode.startswith("async-")
    first = _chunk(_choice(0, "partial output"))
    raw = (_AsyncStream if async_mode else _Stream)([first])
    client = wrap_openai(_Client(raw, async_mode), policy=_CAPTURE)

    async def run_async():
        stream = await client.chat.completions.create(**_ARGS, stream=True)
        if mode == "async-context":
            async with stream as entered:
                assert await anext(entered) is first
        else:
            assert await anext(stream) is first
            await stream.aclose()
        await stream.close()

    if async_mode:
        asyncio.run(run_async())
    else:
        stream = client.chat.completions.create(**_ARGS, stream=True)
        if mode == "context":
            with stream as entered:
                assert next(entered) is first
        else:
            assert next(stream) is first
            stream.close()
        stream.close()

    assert raw.close_calls == 2
    (span,) = sink.spans
    assert span["status"] == "cancelled"
    assert {"usage", "output", "error"}.isdisjoint(span)


@pytest.mark.parametrize("has_response", [False, True])
@pytest.mark.parametrize(
    "mode", ["close", "context", "async-close", "aclose", "async-context"]
)
def test_legacy_stream_cleanup(mode, has_response):
    sink = init()
    chunk = _chunk(_choice(0, "partial output"))
    closed = []

    def close_response():
        closed.append(True)

    async def aclose_response():
        close_response()

    class LegacyStream:
        def __iter__(self):
            return self

        def __next__(self):
            return chunk

    class LegacyAsyncStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return chunk

    async_mode = mode in {"async-close", "aclose", "async-context"}
    raw = LegacyAsyncStream() if async_mode else LegacyStream()
    if has_response:
        raw.response = SimpleNamespace(close=close_response, aclose=aclose_response)
    client = wrap_openai(_Client(raw, async_mode), policy=_CAPTURE)

    async def run_async():
        stream = await client.chat.completions.create(**_ARGS, stream=True)
        if mode == "async-context":
            async with stream as entered:
                assert await anext(entered) is chunk
        else:
            assert await anext(stream) is chunk
            if mode == "aclose":
                await stream.aclose()
            else:
                await stream.close()

    if async_mode:
        asyncio.run(run_async())
    else:
        stream = client.chat.completions.create(**_ARGS, stream=True)
        if mode == "context":
            with stream as entered:
                assert next(entered) is chunk
        else:
            assert next(stream) is chunk
            stream.close()

    assert closed == ([True] if has_response else [])
    (span,) = sink.spans
    assert span["status"] == "cancelled"
    assert {"output", "error"}.isdisjoint(span)


@pytest.mark.parametrize("stage", ["create", "iterate", "close", "body"])
@pytest.mark.parametrize("async_mode", [False, True])
def test_exceptions_propagate_unchanged_and_end_once(stage, async_mode):
    sink = init()
    marker = "synthetic-exception-payload"
    error = RuntimeError(marker)
    raw = (_AsyncStream if async_mode else _Stream)(
        [error] if stage == "iterate" else []
    )
    raw.close_error = error if stage == "close" else None
    client = wrap_openai(_Client(error if stage == "create" else raw, async_mode))

    async def run_async():
        stream = await client.chat.completions.create(**_ARGS, stream=True)
        async with stream:
            if stage == "iterate":
                await anext(stream)
            elif stage == "body":
                raise error

    def run_sync():
        stream = client.chat.completions.create(**_ARGS, stream=True)
        with stream:
            if stage == "iterate":
                next(stream)
            elif stage == "body":
                raise error

    with pytest.raises(RuntimeError) as raised:
        if async_mode:
            asyncio.run(run_async())
        else:
            run_sync()

    assert raised.value is error
    (span,) = sink.spans
    assert span["status"] == "error"
    assert span["error"] == {"class": "RuntimeError"}
    assert marker not in json.dumps(span)
    if stage in {"body", "iterate"}:
        assert raw.exit_args[0][1] is error


@pytest.mark.parametrize("async_mode", [False, True])
def test_stream_error_ignores_overridden_class(async_mode):
    class ProviderError(RuntimeError):
        @property
        def __class__(self):
            return StopAsyncIteration if async_mode else StopIteration

    sink = init()
    error = ProviderError("synthetic provider failure")
    raw = (_AsyncStream if async_mode else _Stream)([error])
    client = wrap_openai(_Client(raw, async_mode))

    async def run_async():
        stream = await client.chat.completions.create(**_ARGS, stream=True)
        await anext(stream)

    with pytest.raises(ProviderError) as raised:
        if async_mode:
            asyncio.run(run_async())
        else:
            next(client.chat.completions.create(**_ARGS, stream=True))

    assert raised.value is error
    (span,) = sink.spans
    assert span["status"] == "error"
    assert span["error"] == {"class": "ProviderError"}


def test_task_cancellation_during_iteration_preserves_parent_and_caller_context():
    sink = init()

    async def run():
        waiting = asyncio.Event()

        class WaitingStream(_AsyncStream):
            async def __anext__(self):
                log_event("provider-wait")
                waiting.set()
                await asyncio.Event().wait()

        provider_stream = WaitingStream([])
        client = wrap_openai(_Client(provider_stream, async_mode=True))

        @observe("parent")
        async def parent():
            stream = await client.chat.completions.create(**_ARGS, stream=True)
            async with stream:
                log_event("caller-event")
                pending = asyncio.create_task(anext(stream))
                await waiting.wait()
                message = "synthetic cancellation"
                pending.cancel(message)
                with pytest.raises(
                    asyncio.CancelledError,
                    match=message if sys.version_info >= (3, 11) else None,
                ):
                    await pending

        await parent()

    asyncio.run(run())
    model, parent = sink.spans
    assert model["status"] == "cancelled"
    assert model["error"] == {"class": "CancelledError"}
    assert model["parent_span_id"] == parent["span_id"]
    assert model["trace_id"] == parent["trace_id"]
    assert [event["name"] for event in model["events"]] == ["provider-wait"]
    assert [event["name"] for event in parent["events"]] == ["caller-event"]


def test_capture_excludes_credentials_and_sanitizes_allowed_text(caplog):
    sink = init()
    marker = "synthetic-credential-marker"
    response = _response(content=f"Bearer {marker}")
    response.choices[0].message.headers = {"Authorization": marker}

    class CredentialClient(_Client):
        def __getattr__(self, name):
            if name in {
                "api_key",
                "headers",
                "default_headers",
                "organization",
                "base_url",
            }:
                pytest.fail(f"adapter inspected {name}")
            raise AttributeError(name)

    original = CredentialClient(response)
    client = wrap_openai(original, policy=_CAPTURE)
    client.chat.completions.create(
        model=f"sk-{marker}",
        api_key=marker,
        organization=marker,
        base_url=f"https://user:{marker}@example.test",
        extra_headers={"Authorization": marker},
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "keep this"},
                    {"type": "text", "text": f"password={marker}"},
                    {"type": "image_url", "image_url": {"url": marker}},
                ],
                "headers": {"Authorization": marker},
                "api_key": marker,
                "organization": marker,
                "base_url": marker,
                "tool_calls": [{"arguments": marker}],
            }
        ],
    )
    (span,) = sink.spans
    assert original.chat.completions.calls[0]["extra_headers"] == {
        "Authorization": marker
    }
    assert marker not in json.dumps(span)
    assert marker not in caplog.text
    assert span["input"]["value"] == [{"role": "user", "content": "[masked]"}]
    assert span["output"]["value"] == [{"role": "assistant", "content": "[masked]"}]


def test_stream_redacts_credentials_split_across_chunks():
    sink = init()
    raw = _Stream(
        [_chunk(_choice(0, "Bearer syn")), _chunk(_choice(0, "thetic-marker"))]
    )
    client = wrap_openai(_Client(raw), policy=_CAPTURE)
    list(client.chat.completions.create(**_ARGS, stream=True))
    (span,) = sink.spans
    assert "usage" not in span
    assert span["output"]["value"] == [{"content": "[masked]"}]


@pytest.mark.parametrize(
    "parts",
    [
        ("sk-", "synthetic-marker"),
        ("prefix", "sk-synthetic-marker", "suffix"),
        ("prefix", "sk-", "synthetic-marker", "suffix"),
        ("prefix", "Bearer", "synthetic-marker"),
        ("4111" + "1111", "1111" + "1111"),
        ("order 5", "4111" + "1111" * 3),
    ],
    ids=[
        "split-key",
        "key-after-word",
        "split-key-after-word",
        "bearer-after-word",
        "split-card",
        "card-after-digit",
    ],
)
def test_multipart_capture_masks_credentials_split_across_text_parts(parts):
    sink = init()
    client = wrap_openai(_Client(_response()), policy=_CAPTURE)
    client.chat.completions.create(
        model="test-model",
        messages=[
            {
                "role": "user",
                "content": [{"type": "text", "text": part} for part in parts],
            }
        ],
    )
    (span,) = sink.spans
    assert span["input"]["value"] == [{"role": "user", "content": "[masked]"}]


def test_multipart_capture_joins_only_text_parts():
    sink = init()
    client = wrap_openai(_Client(_response()), policy=_CAPTURE)
    client.chat.completions.create(
        model="test-model",
        messages=[
            {
                "role": "user",
                "content": (
                    {"type": "text", "text": "first"},
                    {"type": "image_url", "image_url": {"url": "ignored"}},
                    {"type": "text", "text": "second"},
                ),
            }
        ],
    )
    (span,) = sink.spans
    assert span["input"] == {
        "state": "captured",
        "value": [{"role": "user", "content": "first second"}],
    }


def test_oversized_messages_and_stream_deltas_use_shared_capture_limits():
    sink = init()
    raw = _Stream([_chunk(_choice(0, "a" * 4096)), _chunk(_choice(0, "b"))])
    client = wrap_openai(_Client(raw), policy=_CAPTURE)
    list(
        client.chat.completions.create(
            model="test-model",
            messages=[{"role": "user", "content": "a" * 4097}],
            stream=True,
        )
    )
    (span,) = sink.spans
    assert span["input"] == {"state": "truncated", "value": [{"role": "user"}]}
    assert span["output"] == {"state": "truncated", "value": [{}]}


def test_iterable_input_is_forwarded_without_consumption():
    sink = init()
    original = _Client(_response())
    client = wrap_openai(original, policy=_CAPTURE)
    messages = iter(_MESSAGES)
    client.chat.completions.create(model="test-model", messages=messages)
    assert original.chat.completions.calls[0]["messages"] is messages
    assert next(messages) is _MESSAGES[0]
    (span,) = sink.spans
    assert "input" not in span


def test_sink_failure_preserves_provider_result_and_error():
    class FailingSink:
        def emit(self, span):
            raise OSError("synthetic sink failure")

    init(FailingSink())
    response = _response()
    error = RuntimeError("synthetic provider failure")
    assert wrap_openai(_Client(response)).chat.completions.create(**_ARGS) is response
    with pytest.raises(RuntimeError) as raised:
        wrap_openai(_Client(error)).chat.completions.create(**_ARGS)
    assert raised.value is error


def test_example_can_be_imported_with_no_provider(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "openai", None)
    example = Path(__file__).resolve().parents[3] / "examples" / "01_basic_openai.py"
    assert callable(runpy.run_path(str(example))["main"])
    assert capsys.readouterr().out == ""
