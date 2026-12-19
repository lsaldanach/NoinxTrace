class IngestError(Exception):
    """A v1 failure with an optional pointer to a public schema location."""

    def __init__(self, status: int, code: str, pointer: str | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.pointer = pointer


def invalid_batch(pointer: str | None = None) -> IngestError:
    return IngestError(422, "invalid_batch", pointer)


def payload_too_large() -> IngestError:
    return IngestError(413, "payload_too_large")
