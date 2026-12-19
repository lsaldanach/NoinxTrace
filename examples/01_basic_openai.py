"""Run one explicitly configured OpenAI call and inspect its local model span."""

import os


def main() -> None:
    model = os.environ.get("OPENAI_MODEL")
    if not model:
        raise SystemExit(
            "Set OPENAI_MODEL and configure your OpenAI client credentials."
        )

    from noinxtrace import init
    from noinxtrace.wrappers.openai import wrap_openai
    from openai import OpenAI

    sink = init()
    with wrap_openai(OpenAI()) as client:
        client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with one word: hello."}],
        )
    span = sink.spans[0]
    print(f"Model span status: {span['status']}")
    if "usage" in span:
        print(f"Reported usage: {span['usage']}")


if __name__ == "__main__":
    main()
