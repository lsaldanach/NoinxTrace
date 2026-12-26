"""Execute the getting-started example against an in-process transport."""

import io
import json
import os
import re
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "GETTING-STARTED.md"


class GettingStartedExampleTest(unittest.TestCase):
    def test_documented_example_exports_a_parent_and_model_span(self):
        snippets = re.findall(
            r"^```python\n(.*?)^```$",
            GUIDE.read_text(encoding="utf-8"),
            re.MULTILINE | re.DOTALL,
        )
        # The offline example, then the one that uses a real provider client.
        self.assertEqual(len(snippets), 2)
        sdk_path = ROOT / "packages" / "sdk"
        with patch.object(sys, "path", [str(sdk_path), *sys.path]):
            import noinxtrace
            from noinxtrace.exporter import HttpTransport, TransportResponse

        key = "_".join(("nxt", "d" * 32, "e" * 64))
        spans = []
        targets = []

        def send(transport, body, timeout):
            targets.append((transport._host, transport._port, transport._path))
            self.assertTrue(
                transport._authorization == f"Bearer {key}",
                "the SDK must read the key file",
            )
            batch = json.loads(body)
            spans.extend(batch["spans"])
            ack = {
                "batch_id": batch["batch_id"],
                "accepted": len(batch["spans"]),
                "duplicates": 0,
            }
            return TransportResponse(200, json.dumps(ack).encode("utf-8"))

        self.addCleanup(noinxtrace.init)
        with tempfile.TemporaryDirectory() as folder:
            key_path = Path(folder) / "test.key"
            source = Path(folder) / "trace_agent.py"
            source.write_text(snippets[0], encoding="utf-8")
            fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(key + "\n")
            out = io.StringIO()
            with (
                patch.dict(os.environ, {"NOINXTRACE_INGEST_KEY_FILE": str(key_path)}),
                patch.object(HttpTransport, "send", send),
                redirect_stdout(out),
            ):
                os.environ.pop("NOINXTRACE_INGEST_KEY", None)
                os.environ.pop("NOINXTRACE_ENDPOINT", None)
                example = runpy.run_path(str(source))
                example["main"]()

        self.assertEqual(set(targets), {("127.0.0.1", 8000, "/v1/ingest")})

        self.assertIn("Acknowledged spans: 2", out.getvalue())
        self.assertFalse(key in out.getvalue())
        self.assertEqual(len(spans), 2)
        parent = next(span for span in spans if span["name"] == "run_agent")
        model = next(span for span in spans if span["kind"] == "model")
        self.assertEqual(parent["events"][0]["name"], "lookup.finished")
        self.assertEqual(model["trace_id"], parent["trace_id"])
        self.assertEqual(model["parent_span_id"], parent["span_id"])
        self.assertNotIn("input", model)
        self.assertNotIn("output", model)

    def test_provider_example_traces_a_chat_call(self):
        snippet = re.findall(
            r"^```python\n(.*?)^```$",
            GUIDE.read_text(encoding="utf-8"),
            re.MULTILINE | re.DOTALL,
        )[1]
        with patch.object(sys, "path", [str(ROOT / "packages" / "sdk"), *sys.path]):
            import noinxtrace
            from noinxtrace.sink import InMemorySink

        sink = InMemorySink()

        def create(*, model, messages):
            message = SimpleNamespace(content="Hello")
            return SimpleNamespace(
                model=model, choices=[SimpleNamespace(message=message)], usage=None
            )

        class OpenAI:
            chat = SimpleNamespace(completions=SimpleNamespace(create=create))

        def init_from_env():
            noinxtrace.init(sink)
            return True

        self.addCleanup(noinxtrace.init)
        out = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=OpenAI)}),
            patch.dict(os.environ, {"OPENAI_MODEL": "synthetic-chat"}),
            patch.object(noinxtrace, "init_from_env", init_from_env),
            redirect_stdout(out),
        ):
            source = Path(folder) / "trace_openai.py"
            source.write_text(snippet, encoding="utf-8")
            runpy.run_path(str(source))

        self.assertIn("Hello", out.getvalue())
        self.assertEqual([span["kind"] for span in sink.spans], ["model", "custom"])


if __name__ == "__main__":
    unittest.main()
