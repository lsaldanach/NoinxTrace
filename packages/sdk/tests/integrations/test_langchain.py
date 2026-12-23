import asyncio
import json
import sys
from typing import TypedDict
from uuid import uuid4

import pytest

from noinxtrace import init, observe
from noinxtrace.capture import CapturePolicy

if sys.version_info < (3, 11):
    pytest.skip("The langchain extra requires Python 3.11+", allow_module_level=True)

pytest.importorskip("langchain_core")

from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.tools import ToolException, tool

from noinxtrace.integrations.langchain import LangChainCallback


class State(TypedDict):
    prompt: str
    answer: str


@tool
def uppercase(text: str) -> str:
    """Uppercase the supplied text."""
    return text.upper()


@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
def test_graph_chain_model_and_tool_keep_parentage(mode):
    pytest.importorskip("langgraph.graph")
    from langgraph.graph import END, START, StateGraph

    sink = init()
    handler = LangChainCallback()
    config = {"callbacks": [handler, handler], "run_name": "test_graph"}
    model = FakeListChatModel(responses=["hello"])

    def node(state: State, config: RunnableConfig):
        message = model.invoke(state["prompt"], config=config)
        return {"answer": uppercase.invoke({"text": message.content}, config=config)}

    async def anode(state: State, config: RunnableConfig):
        message = await model.ainvoke(state["prompt"], config=config)
        return {
            "answer": await uppercase.ainvoke({"text": message.content}, config=config)
        }

    graph = StateGraph(State)
    graph.add_node("answer_node", RunnableLambda(node, afunc=anode))
    graph.add_edge(START, "answer_node")
    graph.add_edge("answer_node", END)
    app = graph.compile()
    state = {"prompt": "hello"}

    @observe("request")
    def run():
        if mode == "stream":
            return list(app.stream(state, config=config, stream_mode="updates"))
        return app.invoke(state, config=config)

    @observe("request")
    async def arun():
        if mode == "astream":
            return [
                item
                async for item in app.astream(
                    state, config=config, stream_mode="updates"
                )
            ]
        return await app.ainvoke(state, config=config)

    result = asyncio.run(arun()) if mode.startswith("a") else run()
    if mode.endswith("stream"):
        assert result == [{"answer_node": {"answer": "HELLO"}}]
    else:
        assert result == {"prompt": "hello", "answer": "HELLO"}
    spans = {span["span_id"]: span for span in sink.spans}
    [request] = [span for span in spans.values() if span["name"] == "request"]
    [graph_span] = [span for span in spans.values() if span["name"] == "test_graph"]
    [node_span] = [
        span
        for span in spans.values()
        if span["name"] == "answer_node" and span["kind"] == "agent"
    ]
    assert graph_span["parent_span_id"] == request["span_id"]
    assert node_span["parent_span_id"] == graph_span["span_id"]
    for kind in ("model", "tool"):
        [child] = [span for span in spans.values() if span["kind"] == kind]
        parent = spans[child["parent_span_id"]]
        while parent["span_id"] != node_span["span_id"]:
            assert parent["kind"] == "custom"
            parent = spans[parent["parent_span_id"]]
        assert "usage" not in child
    assert {span["trace_id"] for span in spans.values()} == {request["trace_id"]}
    assert {span["status"] for span in spans.values()} == {"success"}
    assert not any("input" in span or "output" in span for span in spans.values())
    assert not handler._runs


@pytest.mark.parametrize("async_mode", [False, True])
def test_chat_stream_keeps_chunks_and_captures_only_final_output(async_mode):
    sink = init()
    handler = LangChainCallback(policy=CapturePolicy(capture_output=True))
    config = {"callbacks": [handler]}
    model = FakeListChatModel(responses=["hi"])

    async def arun():
        return [chunk.content async for chunk in model.astream("hello", config=config)]

    chunks = (
        asyncio.run(arun())
        if async_mode
        else [chunk.content for chunk in model.stream("hello", config=config)]
    )
    assert "".join(chunks) == "hi"
    [span] = sink.spans
    assert span["status"] == "success"
    assert span["output"]["value"] == [[{"role": "assistant", "content": "hi"}]]
    assert "input" not in span
    assert "usage" not in span


def test_reported_chat_usage_and_capture_redaction():
    sink = init()
    flags = CapturePolicy(capture_input=True, capture_output=True, version=7)
    handler = LangChainCallback(policy=flags)
    config = {"callbacks": [handler]}
    messages = [HumanMessage(content="Bearer nt39-synthetic-prompt")]
    reply = AIMessage(
        content="safe reply",
        usage_metadata={"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
    )
    model = GenericFakeChatModel(messages=iter([reply]))
    assert model.invoke(messages, config=config).content == reply.content
    assert uppercase.invoke({"text": "secret_nt39_tool_marker"}, config=config) == (
        "SECRET_NT39_TOOL_MARKER"
    )
    model_span, tool_span = sink.spans
    assert model_span["usage"] == {"input_tokens": 3, "output_tokens": 0}
    assert model_span["capture_policy_version"] == 7
    assert model_span["output"]["value"] == [
        [{"role": "assistant", "content": "safe reply"}]
    ]
    for span in (model_span, tool_span):
        assert "input" in span
        assert "nt39" not in json.dumps(span).lower()


def test_failure_and_task_cancellation_preserve_application_exceptions():
    sink = init()
    handler = LangChainCallback(policy=CapturePolicy(capture_output=True))
    config = {"callbacks": [handler]}
    original = RuntimeError("exception-marker-nt39")

    def fail(_):
        raise original

    with pytest.raises(RuntimeError) as caught:
        RunnableLambda(fail).invoke("hello", config=config)
    assert caught.value is original

    async def cancel():
        entered = asyncio.Event()

        async def wait(_):
            entered.set()
            await asyncio.Future()

        task = asyncio.create_task(RunnableLambda(wait).ainvoke("hello", config=config))
        await entered.wait()
        task.cancel("cancel-marker-nt39")
        # Python 3.10 does not carry the cancel message through the task, so
        # assert the exception type rather than its text.
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    failed, cancelled = sink.spans
    assert failed["status"] == "error"
    assert failed["error"] == {"class": "RuntimeError"}
    assert cancelled["status"] == "cancelled"
    assert cancelled["error"] == {"class": "CancelledError"}
    assert "marker" not in json.dumps(sink.spans)
    assert not handler._runs


@pytest.mark.parametrize("tool_call", [False, True])
def test_handled_tool_exception_text_stays_out_of_tool_and_chat_capture(tool_call):
    sink = init()
    config = {
        "callbacks": [
            LangChainCallback(
                policy=CapturePolicy(capture_input=True, capture_output=True)
            )
        ]
    }
    marker = "handled tool exception marker nt39"

    @tool
    def fail(text: str) -> str:
        """Return a handled error."""
        raise ToolException(marker)

    fail.handle_tool_error = True
    args = {"text": "safe input"}
    value = (
        {"type": "tool_call", "args": args, "id": "test-call"} if tool_call else args
    )
    result = fail.invoke(value, config=config)

    [span] = sink.spans
    assert span["input"]["value"] == args
    assert "output" not in span
    if tool_call:
        assert result.content == marker
        assert span["status"] == "error"
        model = FakeListChatModel(responses=["safe answer"])
        assert model.invoke([result], config=config).content == "safe answer"
        assert sink.spans[-1]["input"]["value"] == [[{"role": "tool"}]]
    else:
        assert result == marker
    assert marker not in json.dumps(sink.spans)


def test_successful_tool_message_captures_content_without_artifact():
    sink = init()
    handler = LangChainCallback(policy=CapturePolicy(capture_output=True))
    run_id = uuid4()
    message = ToolMessage(
        "safe output", tool_call_id="test", artifact="private-artifact"
    )
    handler.on_tool_start({}, "input", run_id=run_id)
    handler.on_tool_end(message, run_id=run_id)
    [span] = sink.spans
    assert span["output"]["value"] == {"role": "tool", "content": "safe output"}
    assert "private-artifact" not in json.dumps(span)


def test_callback_and_sink_failure_preserve_result(monkeypatch):
    class FailingSink:
        def emit(self, span):
            raise RuntimeError("synthetic sink failure")

    init(FailingSink())
    handler = LangChainCallback()
    config = {"callbacks": [handler]}
    runnable = RunnableLambda(lambda value: value)
    assert runnable.invoke("safe result", config=config) == "safe result"

    def broken_start(*args, **kwargs):
        raise RuntimeError("synthetic callback failure")

    monkeypatch.setattr(handler, "_start", broken_start)
    assert runnable.invoke("safe result", config=config) == "safe result"
    assert not handler._runs


def test_duplicate_and_late_end_do_not_emit_extra_spans():
    sink = init()
    handler = LangChainCallback()
    run_id = uuid4()
    handler.on_chain_start({}, "first", run_id=run_id, name="first")
    handler.on_chain_end("result", run_id=run_id)
    handler.on_chain_error(RuntimeError("synthetic"), run_id=run_id)
    assert [span["name"] for span in sink.spans] == ["first"]


def test_reused_run_id_does_not_cross_sinks():
    first = init()
    handler = LangChainCallback(policy=CapturePolicy(capture_output=True))
    run_id = uuid4()
    inputs = {"text": "same input object"}
    handler.on_chain_start({}, inputs, run_id=run_id)
    second = init()
    handler.on_chain_start({}, inputs, run_id=run_id)
    child = uuid4()
    handler.on_chain_start({}, inputs, run_id=child, parent_run_id=run_id)
    handler.on_chain_end("child result", run_id=child)
    handler.on_chain_end("second result", run_id=run_id)
    handler.on_chain_end("first result", run_id=run_id)
    assert not first.spans
    assert not second.spans
    assert not handler._runs


def test_foreign_sdk_scope_cannot_attach_to_or_finish_a_run():
    first = init()
    handler = LangChainCallback(policy=CapturePolicy(capture_output=True))
    parent, child = uuid4(), uuid4()
    handler.on_chain_start({}, "first", run_id=parent)
    second = init()

    @observe("other request")
    def other_request():
        handler.on_chain_start({}, "second", run_id=child, parent_run_id=parent)
        handler.on_chain_end("private child result", run_id=child)
        handler.on_chain_end("private foreign result", run_id=parent)

    other_request()
    handler.on_chain_end("first result", run_id=parent)
    [span] = first.spans
    assert span["output"]["value"] == "first result"
    assert [span["name"] for span in second.spans] == ["other request"]
    assert not handler._runs
