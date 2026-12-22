"""Trace OpenAI-style chat calls with a local fake client and a fake transport.

Run it as-is for an offline demo that needs no key and no network. It shows
three capture states, unknown token usage and one retried delivery.

For one real call, pass ``--live``. That path needs ``OPENAI_MODEL``, the
optional OpenAI v1 package and your own ``OPENAI_API_KEY`` in the environment.
It spends provider credits, and the example never prints the key.
"""

import os
import sys

from noinxtrace import BatchExporter, ExporterConfig, init, observe, shutdown
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.openai import wrap_openai

QUESTION = "Reply with one word: hello."
OFFICIAL_API = ("https://api.openai.com", "https://api.openai.com/v1")
_CAPTURE = CapturePolicy(capture_input=True, capture_output=True)


def run_offline():
    """Run the fake calls. Return the spans the fake transport acknowledged."""
    from _fakes import (
        PRIVATE_MARKER,
        FakeTransport,
        chat_response,
        fake_openai,
        offline_guard,
    )

    # The fake answers 503 once, so the exporter retries the batch.
    transport = FakeTransport(fail_first=1)
    config = ExporterConfig(max_attempts=3, flush_at_exit=False)
    exporter = BatchExporter(
        transport, config=config, sleep=lambda _: None, jitter=lambda: 0.0
    )
    init(exporter)
    client = fake_openai(
        chat_response("hello", usage=(12, 1)),
        chat_response("hello again", usage=None),
        chat_response(f"token={PRIVATE_MARKER}", usage=(14, 3)),
    )

    @observe("example.basic", kind="agent")
    def ask():
        # Default policy: no prompt or response text leaves the process.
        plain = wrap_openai(client)
        plain.chat.completions.create(
            model="fake-chat-model", messages=[{"role": "user", "content": QUESTION}]
        )
        # Opt in per client view, and only for text you approve.
        approved = wrap_openai(client, policy=_CAPTURE)
        approved.chat.completions.create(
            model="fake-chat-model", messages=[{"role": "user", "content": QUESTION}]
        )
        # Credential-looking text is masked even when capture is on.
        approved.chat.completions.create(
            model="fake-chat-model",
            messages=[{"role": "user", "content": f"token={PRIVATE_MARKER}"}],
        )

    with offline_guard():
        try:
            ask()
        finally:
            diagnostics = shutdown(timeout=5)
            init()
    return transport.spans, diagnostics


def run_live():
    model = os.environ.get("OPENAI_MODEL")
    if not model or not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("Live mode needs OPENAI_MODEL and OPENAI_API_KEY to be set.")
    # The key would be sent to whatever address is configured, so only the
    # official API is accepted.
    for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE"):
        override = os.environ.get(name)
        if override is not None and override.rstrip("/") not in OFFICIAL_API:
            raise SystemExit(
                f"Live mode refuses {name} unless it is https://api.openai.com."
            )
    try:
        from openai import OpenAI
    except ImportError:
        raise SystemExit("Live mode needs the optional openai package.") from None

    sink = init()
    with OpenAI() as provider:
        wrap_openai(provider).chat.completions.create(
            model=model, messages=[{"role": "user", "content": QUESTION}]
        )
    return sink.spans


def _describe(spans, diagnostics=None):
    from _fakes import capture_state, trace_ids

    ids = trace_ids(spans)
    print(f"Trace ID: {ids[0]}")
    for span in spans:
        if span["kind"] != "model":
            continue
        usage = span.get("usage")
        tokens = (
            f"{usage.get('input_tokens', '?')} in / {usage.get('output_tokens', '?')} out"
            if usage
            else "unknown"
        )
        print(
            f"  {span['name']} {span['status']} | tokens: {tokens} | "
            f"input {capture_state(span.get('input'))}, "
            f"output {capture_state(span.get('output'))}"
        )
    if diagnostics is not None:
        print(
            f"Delivery: {diagnostics.acked_spans} acknowledged, "
            f"{diagnostics.retries} retries, {diagnostics.dropped_spans} dropped"
        )


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if args not in ([], ["--live"]):
        print("usage: 01_basic_openai.py [--live]", file=sys.stderr)
        return 2
    if args:
        spans = run_live()
        print(f"Trace ID: {spans[0]['trace_id']}")
        print(f"Model span status: {spans[0]['status']}")
        if "usage" in spans[0]:
            print(f"Reported usage: {spans[0]['usage']}")
        return 0 if spans[0]["status"] == "success" else 1

    spans, diagnostics = run_offline()
    _describe(spans, diagnostics)
    models = [span for span in spans if span["kind"] == "model"]
    ok = (
        len(spans) == 4
        and len(models) == 3
        and sum("usage" not in span for span in models) == 1
        and diagnostics.retries == 1
        and diagnostics.dropped_spans == 0
        and diagnostics.acked_spans == 4
    )
    if not ok:
        print(
            "The offline example did not produce the expected trace.", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
