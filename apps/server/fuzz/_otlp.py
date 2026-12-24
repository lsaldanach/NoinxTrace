"""Shared OTLP properties: documented errors and a valid native mapping."""

import json

from app.ingest.decode import decode
from app.ingest.errors import IngestError
from app.ingest.otlp_mapping import map_batch
from app.ingest.validation import validate_batch

# The statuses and codes that the v1 contract allows once the body is read.
ERRORS = {
    (400, "malformed_json"),
    (413, "payload_too_large"),
    (422, "invalid_batch"),
}


def check_error(error: IngestError) -> None:
    assert (error.status, error.code) in ERRORS, (error.status, error.code)


def check_mapping(data: object, *, protobuf: bool) -> None:
    """Map decoded OTLP the way the route does and check what would be stored."""
    try:
        mapped = map_batch(data, protobuf=protobuf)
        batch = validate_batch(mapped)
    except IngestError as error:
        check_error(error)
        return
    # Content is reduced to a marker: the server policy is metadata only.
    for span in batch.spans:
        for field in ("input", "output"):
            assert span.get(field, {"state": "masked"}) == {"state": "masked"}
    # A native client could send the accepted batch, within the same limits.
    encoded = json.dumps(mapped, ensure_ascii=False, separators=(",", ":")).encode()
    assert validate_batch(decode(encoded)) == batch
