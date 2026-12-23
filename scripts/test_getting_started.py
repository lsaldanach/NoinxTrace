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
        self.assertEqual(len(snippets), 1)
        sdk_path = ROOT / "packages" / "sdk"
        with patch.object(sys, "path", [str(sdk_path), *sys.path]):
            import noinxtrace
            from noinxtrace.exporter import TransportResponse

        key = "_".join(("nxt", "d" * 32, "e" * 64))
        real_transport = noinxtrace.HttpTransport
        spans = []

        class FakeTransport:
            def send(self, body, timeout):
                batch = json.loads(body)
                spans.extend(batch["spans"])
                ack = {
                    "batch_id": batch["batch_id"],
                    "accepted": len(batch["spans"]),
                    "duplicates": 0,
                }
                return TransportResponse(200, json.dumps(ack).encode("utf-8"))

        def local_transport(endpoint, token):
            self.assertEqual(endpoint, "http://127.0.0.1:8000/v1/ingest")
            self.assertTrue(token == key, "the SDK must read the key file")
            real_transport(endpoint, token)
            return FakeTransport()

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
                patch.object(noinxtrace, "HttpTransport", local_transport),
                redirect_stdout(out),
            ):
                example = runpy.run_path(str(source))
                example["main"](key_path)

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


if __name__ == "__main__":
    unittest.main()
