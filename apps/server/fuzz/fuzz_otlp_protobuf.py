"""OTLP/HTTP with a protobuf body: wire checks, decoding, mapping and validation.

Needs the otlp extra.
"""

from pathlib import Path

import atheris
from _run import run

with atheris.instrument_imports(
    include=["app", "_otlp", "google.protobuf.json_format"]
):
    # Fail at start, not with 415 on every input, when the otlp extra is missing.
    import opentelemetry.proto.collector.trace.v1.trace_service_pb2  # noqa: F401
    from _otlp import check_error, check_mapping

    from app.ingest.errors import IngestError
    from app.ingest.otlp_mapping import decode_protobuf

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "otlp"


def test_one_input(data: bytes) -> None:
    try:
        value = decode_protobuf(data)
    except IngestError as error:
        check_error(error)
        return
    check_mapping(value, protobuf=True)


if __name__ == "__main__":
    seeds = [path.read_bytes() for path in sorted(FIXTURES.glob("*.pb"))]
    run(test_one_input, seeds, max_len=16_384)
