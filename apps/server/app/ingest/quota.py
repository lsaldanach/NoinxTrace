"""Per-project request budget for one server process."""

from collections import OrderedDict
from collections.abc import Callable
from math import ceil
from time import monotonic
from typing import Protocol
from uuid import UUID


class IngestQuota(Protocol):
    def take(self, project_id: UUID) -> int | None:
        """Consume one request or return a bounded retry delay in seconds."""


class ProjectTokenBucket:
    def __init__(
        self, burst: int, per_minute: int, *, clock: Callable[[], float] = monotonic
    ) -> None:
        self._burst = burst
        self._rate = per_minute / 60
        self._refill_time = burst / self._rate
        self._clock = clock
        self._buckets: OrderedDict[UUID, tuple[float, float]] = OrderedDict()

    def take(self, project_id: UUID) -> int | None:
        now = self._clock()
        while self._buckets:
            oldest = next(iter(self._buckets.values()))[0]
            if now - oldest < self._refill_time:
                break
            self._buckets.popitem(last=False)

        last, tokens = self._buckets.pop(project_id, (now, float(self._burst)))
        tokens = min(self._burst, tokens + (now - last) * self._rate)
        if tokens < 1:
            self._buckets[project_id] = (now, tokens)
            return min(60, max(1, ceil((1 - tokens) / self._rate)))
        self._buckets[project_id] = (now, tokens - 1)
        return None
