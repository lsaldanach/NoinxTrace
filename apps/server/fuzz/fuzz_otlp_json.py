"""OTLP/HTTP with a JSON body: decoding, mapping and native validation."""

from pathlib import Path

import atheris
from _json_mutator import mutate
from _run import run

with atheris.instrument_imports(include=["app", "_otlp"]):
    from _otlp import check_error, check_mapping

    from app.ingest.errors import IngestError
    from app.ingest.otlp_mapping import decode_json

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "otlp"


def test_one_input(data: bytes) -> None:
    try:
        value = decode_json(data)
    except IngestError as error:
        check_error(error)
        return
    check_mapping(value, protobuf=False)


if __name__ == "__main__":
    seeds = [path.read_bytes() for path in sorted(FIXTURES.glob("*.json"))]
    run(test_one_input, seeds, max_len=16_384, mutator=mutate)
