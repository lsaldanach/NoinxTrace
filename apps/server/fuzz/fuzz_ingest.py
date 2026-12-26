"""Native ingestion: strict decoding followed by v1 record validation."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import atheris
from _json_mutator import mutate
from _run import run

with atheris.instrument_imports(include=["app"]):
    from app.ingest.decode import MAX_BODY_BYTES, decode
    from app.ingest.errors import IngestError
    from app.ingest.validation import validate_batch

FIXTURES = Path(__file__).resolve().parents[3] / "docs" / "contracts" / "v1"
# A fixed server clock, so a saved input always replays the same way.
NOW = datetime(2027, 1, 1, tzinfo=UTC)
# The statuses, codes and pointers that the v1 contract allows for this path.
ERRORS = {
    (400, "malformed_json"),
    (413, "payload_too_large"),
    (422, "invalid_batch"),
    (422, "unsupported_schema_version"),
}
POINTER = re.compile(
    json.loads((FIXTURES / "error.schema.json").read_bytes())["properties"]["pointer"][
        "pattern"
    ]
)


def check_error(error: IngestError) -> None:
    assert (error.status, error.code) in ERRORS, (error.status, error.code)
    assert error.pointer is None or POINTER.search(error.pointer), error.pointer


def test_one_input(data: bytes) -> None:
    try:
        value = decode(data)
    except IngestError as error:
        check_error(error)
        return
    # An accepted value survives a re-encoding unchanged. The new encoding can be
    # longer than the input (1E2 becomes 100.0), so stay within the body limit.
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) <= MAX_BODY_BYTES:
        assert decode(encoded) == value
    try:
        batch = validate_batch(value, now=NOW)
    except IngestError as error:
        check_error(error)
        return
    assert 1 <= len(batch.spans) <= 100


if __name__ == "__main__":
    seeds = [path.read_bytes() for path in sorted((FIXTURES / "fixtures").iterdir())]
    run(test_one_input, seeds, max_len=16_384, mutator=mutate)
