"""Trace and evaluate a fictional retrieval pipeline entirely in memory.

Retrieval reads synthetic documents, a fake model writes the answer and an
in-memory sink keeps the spans. Nothing leaves the process. Prompt and response
text is captured only for the first case, to show the three capture states.
"""

import sys

from noinxtrace import init, log_event, observe
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.openai import wrap_openai

DOCUMENTS = {
    "harbor-hours": "The fictional harbor library opens at 09:00.",
    "harbor-price": "Admission to the fictional harbor library is free.",
}

# This object also matches the body for a dataset revision in the dashboard API.
REVISION = {
    "version": 1,
    "cases": [
        {
            "provenance": "synthetic",
            "input": {"question": "When does the harbor library open?"},
            "expected_output": "The fictional harbor library opens at 09:00.",
        },
        {
            "provenance": "synthetic",
            "input": {"question": "How much is admission to the harbor library?"},
            "expected_output": "Admission to the fictional harbor library is free.",
        },
    ],
}

# Opt in to captured text per call. The default records metadata only.
CAPTURED = CapturePolicy(capture_input=True, capture_output=True)
METADATA_ONLY = CapturePolicy()


@observe("retrieve fixture", kind="retrieval")
def retrieve(question: str) -> str:
    if "open" in question:
        return DOCUMENTS["harbor-hours"]
    if "admission" in question:
        return DOCUMENTS["harbor-price"]
    return ""


def _fake_model():
    from types import SimpleNamespace

    def create(*, model, messages):
        # The fake answers with the retrieved context, or a fixed fallback.
        context = messages[-1]["content"].partition("Context: ")[2]
        message = SimpleNamespace(
            role="assistant", content=context or "No matching fixture."
        )
        return SimpleNamespace(
            model="fake-chat-model",
            usage=None,
            choices=[SimpleNamespace(message=message)],
        )

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def answer(question: str, *, policy: CapturePolicy = METADATA_ONLY, context=None):
    @observe("offline RAG", kind="agent")
    def run() -> str:
        found = context
        if found is None:
            found = retrieve(question)
            log_event("retrieval complete")
        model = wrap_openai(_fake_model(), policy=policy)
        response = model.chat.completions.create(
            model="fake-chat-model",
            messages=[
                {"role": "user", "content": f"{question} Context: {found}"},
            ],
        )
        return response.choices[0].message.content

    return run()


def run():
    """Evaluate the revision, then probe masking. Return the sink's spans."""
    from _fakes import PRIVATE_MARKER, offline_guard

    sink = init()
    try:
        with offline_guard():
            cases = REVISION["cases"]
            passed = 0
            for index, case in enumerate(cases):
                policy = CAPTURED if index == 0 else METADATA_ONLY
                result = answer(case["input"]["question"], policy=policy)
                passed += result == case["expected_output"]
            # A context that looks like a credential is masked, not stored.
            answer(
                "What does the note say?",
                policy=CAPTURED,
                context=f"token={PRIVATE_MARKER}",
            )
    finally:
        init()
    return sink.spans, passed


def main() -> int:
    from _fakes import PRIVATE_MARKER, capture_state, trace_ids

    spans, passed = run()
    cases = REVISION["cases"]
    print(
        f"Synthetic revision {REVISION['version']} | {passed}/{len(cases)} cases passed"
    )
    print(f"Local spans recorded: {len(spans)}")
    states = []
    for trace_id in trace_ids(spans):
        model = next(
            span
            for span in spans
            if span["trace_id"] == trace_id and span["kind"] == "model"
        )
        states.append(capture_state(model.get("input")))
        print(
            f"Trace ID: {trace_id} (input {states[-1]}, "
            f"output {capture_state(model.get('output'))})"
        )
    if (
        passed != len(cases)
        or states != ["captured", "omitted", "masked"]
        or PRIVATE_MARKER in str(spans)
    ):
        print(
            "The offline pipeline did not produce the expected traces.", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
