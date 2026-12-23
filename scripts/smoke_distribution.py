"""Check an installed noinxtrace distribution against the v1 wire contract.

Run it with the Python of a clean environment: ``python -I -B <this file>``.
It sends nothing. A local transport records the batch that would be posted.
"""

import json
import runpy
from importlib.metadata import distribution
from pathlib import Path

import noinxtrace
from noinxtrace.exporter import TransportResponse

ROOT = Path(__file__).resolve().parents[1]


class RecordingTransport:
    def __init__(self):
        self.bodies = []

    def send(self, body, timeout):
        self.bodies.append(body)
        batch = json.loads(body)
        ack = {
            "batch_id": batch["batch_id"],
            "accepted": len(batch["spans"]),
            "duplicates": 0,
        }
        return TransportResponse(200, json.dumps(ack).encode())


def main():
    installed = distribution("noinxtrace")
    module = Path(noinxtrace.__file__).resolve()
    assert ROOT not in module.parents, f"imported from the checkout: {module}"
    assert all("extra ==" in item for item in installed.requires or ())
    assert any(path.name == "LICENSE" for path in installed.files or ())

    transport = RecordingTransport()
    noinxtrace.init(noinxtrace.BatchExporter(transport))

    @noinxtrace.observe("synthetic.parent", kind="agent")
    def parent():
        noinxtrace.log_event("synthetic event")
        child()

    @noinxtrace.observe("synthetic.child", kind="tool")
    def child():
        return None

    parent()
    result = noinxtrace.shutdown(timeout=5)
    assert result.acked_spans == 2, result

    validate = runpy.run_path(str(ROOT / "docs/contracts/verify.py"))["validate_batch"]
    spans = [span for body in transport.bodies for span in validate(body)["spans"]]
    assert sorted(span["name"] for span in spans) == [
        "synthetic.child",
        "synthetic.parent",
    ]
    print(f"noinxtrace {installed.version}: import, export and v1 contract passed")


if __name__ == "__main__":
    main()
