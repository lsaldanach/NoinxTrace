"""Local sinks for completed spans."""

from collections import deque
from threading import Lock
from typing import Protocol


class Sink(Protocol):
    def emit(self, span: dict[str, object]) -> None:
        """Accept a completed span. Calls may come from multiple threads."""


class InMemorySink:
    """Retain the most recent completed spans in emission order."""

    def __init__(self, capacity: int = 1024) -> None:
        self._spans: deque[dict[str, object]] = deque(maxlen=capacity)
        self._lock = Lock()

    def emit(self, span: dict[str, object]) -> None:
        with self._lock:
            self._spans.append(span)

    @property
    def spans(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._spans)
