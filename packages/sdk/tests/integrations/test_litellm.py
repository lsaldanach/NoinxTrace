import asyncio
import json
import sys
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest

from noinxtrace import init, observe
from noinxtrace.capture import CapturePolicy

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 11), reason="The litellm extra requires Python 3.11+"
)


@pytest.fixture(autouse=True)
def lite(monkeypatch, offline):
    monkeypatch.setenv("LITELLM_OFFLINE_MODE", "true")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("LITELLM_MODE", "PRODUCTION")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    library = pytest.importorskip("litellm")
    monkeypatch.setattr(library, "telemetry", False, raising=False)
    monkeypatch.setattr(library, "disable_token_counter", True, raising=False)
    return library


class QueueSink:
    def __init__(self):
        self.queue = Queue()

    def emit(self, span):
        self.queue.put_nowait(span)

    def get(self):
        return self.queue.get(timeout=10)


_MODEL = "openai/gpt-4o-mini"
_MESSAGES = [{"role": "user", "content": "Bearer nt39-lite-prompt-marker"}]


@pytest.mark.parametrize("mode", ["sync", "async", "stream", "astream"])
def test_mock_completions_keep_result_and_observe_parent(lite, mode, monkeypatch):
    from litellm.litellm_core_utils import litellm_logging

    from noinxtrace.integrations.litellm import LiteLLMCallback

    # LiteLLM initializes its function logger on an async call. A sync
    # integration has to work even when no earlier call initialized that logger.
    if mode == "sync":
        monkeypatch.setattr(litellm_logging, "customLogger", None)
    sink = QueueSink()
    init(sink)
    tracer = LiteLLMCallback(
        policy=CapturePolicy(capture_input=True, capture_output=True)
    )
    stream = mode in ("stream", "astream")

    @observe("request")
    def run():
        with tracer.track() as callbacks:
            result = lite.completion(
                model=_MODEL,
                messages=_MESSAGES,
                mock_response="safe response",
                stream=stream,
                **callbacks,
            )
            if stream:
                text = "".join(chunk.choices[0].delta.content or "" for chunk in result)
            else:
                text = result.choices[0].message.content
        return text, sink.get()

    @observe("request")
    async def arun():
        with tracer.track() as callbacks:
            result = await lite.acompletion(
                model=_MODEL,
                messages=_MESSAGES,
                mock_response="safe response",
                stream=stream,
                **callbacks,
            )
            if stream:
                chunks = [
                    chunk.choices[0].delta.content or "" async for chunk in result
                ]
                text = "".join(chunks)
            else:
                text = result.choices[0].message.content
        return text, await asyncio.to_thread(sink.get)

    text, model = asyncio.run(arun()) if mode in ("async", "astream") else run()
    parent = sink.get()
    assert text == "safe response"
    assert model["name"] == "litellm.completion"
    assert model["kind"] == "model"
    assert model["trace_id"] == parent["trace_id"]
    assert model["parent_span_id"] == parent["span_id"]
    assert model["status"] == "success"
    assert model["output"]["value"] == [
        {"role": "assistant", "content": "safe response"}
    ]
    assert "input" in model
    assert "nt39-lite-prompt-marker" not in json.dumps(model)


def test_missing_usage_defaults_and_duplicate_delivery():
    from noinxtrace.integrations.litellm import LiteLLMCallback

    sink = init()
    tracer = LiteLLMCallback()
    kwargs = {
        "model": _MODEL,
        "messages": _MESSAGES,
        "stream": True,
    }
    chunk = SimpleNamespace(object="chat.completion.chunk")
    response = SimpleNamespace(
        object="chat.completion",
        usage=SimpleNamespace(prompt_tokens=None, completion_tokens=-1),
    )
    with tracer.track() as callbacks:
        logger, async_success = callbacks["success_callback"]
        success = logger.log_success_event
        success(kwargs, chunk, None, None)
        assert not sink.spans
        success(kwargs, response, None, None)
        asyncio.run(async_success(kwargs, response, None, None))
    [span] = sink.spans
    assert span["status"] == "success"
    assert "usage" not in span
    assert "input" not in span
    assert "output" not in span


def test_native_failure_callback_never_queues_exception_text():
    from noinxtrace.integrations.litellm import LiteLLMCallback

    sink = QueueSink()
    init(sink)
    tracer = LiteLLMCallback()
    original = RuntimeError("nt39-lite-exception-marker")
    # Drive the native failure-hook signature with a local double.
    with pytest.raises(RuntimeError) as caught, tracer.track() as callbacks:
        (logger,) = callbacks["failure_callback"]
        logger.log_failure_event(
            {"exception": original, "traceback_exception": str(original)},
            None,
            None,
            None,
        )
        raise original
    assert caught.value is original
    span = sink.get()
    assert span["status"] == "error"
    assert span["error"] == {"class": "RuntimeError"}
    assert "nt39-lite-exception-marker" not in json.dumps(span)
    assert sink.queue.empty()


def test_native_success_callback_reports_usage_and_masks_prompt():
    from noinxtrace.integrations.litellm import LiteLLMCallback

    sink = init()
    policy = CapturePolicy(capture_input=True, version=2)
    response = SimpleNamespace(
        model="gpt-4o-mini",
        usage=SimpleNamespace(prompt_tokens=0, completion_tokens=12),
    )
    with LiteLLMCallback(policy=policy).track() as callbacks:
        logger = callbacks["success_callback"][0]
        logger.log_success_event({"input": _MESSAGES}, response, None, None)
    [span] = sink.spans
    assert span["usage"] == {"input_tokens": 0, "output_tokens": 12}
    assert span["capture_policy_version"] == 2
    assert span["input"]["value"] == [{"role": "user", "content": "[masked]"}]
    assert "output" not in span
    assert _MESSAGES == [{"role": "user", "content": "Bearer nt39-lite-prompt-marker"}]


def test_cancelled_mock_stream_keeps_cancellation(lite):
    from noinxtrace.integrations.litellm import LiteLLMCallback

    sink = init()
    tracer = LiteLLMCallback()

    async def cancel():
        entered = asyncio.Event()

        async def consume():
            with tracer.track() as callbacks:
                stream = await lite.acompletion(
                    model=_MODEL,
                    messages=_MESSAGES,
                    stream=True,
                    mock_response="synthetic stream",
                    **callbacks,
                )
                async for chunk in stream:
                    entered.set()
                    await asyncio.Future()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel("nt39-lite-cancel-marker")
        # Python 3.10 does not carry the cancel message through the task, so
        # assert the exception type rather than its text.
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    [span] = sink.spans
    assert span["status"] == "cancelled"
    assert "nt39-lite-cancel-marker" not in json.dumps(span)


def test_failed_callback_sink_keeps_native_completion_result(lite):
    from noinxtrace.integrations.litellm import LiteLLMCallback

    called = Event()

    class FailingSink:
        def emit(self, span):
            called.set()
            raise RuntimeError("synthetic sink failure")

    init(FailingSink())
    with LiteLLMCallback().track() as callbacks:
        response = lite.completion(
            model=_MODEL,
            messages=_MESSAGES,
            mock_response="safe result",
            **callbacks,
        )
    assert response.choices[0].message.content == "safe result"
    assert called.wait(timeout=10)
