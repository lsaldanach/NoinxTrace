"""Trace and evaluate a fictional retrieval pipeline entirely in memory."""

from noinxtrace import init, log_event, observe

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


@observe("retrieve fixture", kind="retrieval")
def retrieve(question: str) -> str:
    if "open" in question:
        return DOCUMENTS["harbor-hours"]
    if "admission" in question:
        return DOCUMENTS["harbor-price"]
    return ""


@observe("answer from fixture", kind="model")
def answer_from_context(context: str) -> str:
    return context or "No matching fixture."


@observe("offline RAG", kind="agent")
def answer(question: str) -> str:
    context = retrieve(question)
    log_event("retrieval complete")
    return answer_from_context(context)


def main() -> None:
    sink = init()
    cases = REVISION["cases"]
    passed = sum(
        answer(case["input"]["question"]) == case["expected_output"] for case in cases
    )
    print(
        f"Synthetic revision {REVISION['version']} | {passed}/{len(cases)} cases passed"
    )
    print(f"Local spans recorded: {len(sink.spans)}")
    if passed != len(cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
