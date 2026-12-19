"""Project and key request budgets for one server process."""

from collections import OrderedDict
from collections.abc import Callable
from math import ceil
from time import monotonic
from uuid import UUID

from app.core.settings import IngestQuotaSettings

BucketScope = UUID | tuple[UUID, str]


class _TokenBucket:
    def __init__(self, burst: int, per_minute: int) -> None:
        self._burst = burst
        self._rate = per_minute / 60
        self._refill_time = burst / self._rate
        self._buckets: OrderedDict[BucketScope, tuple[float, float]] = OrderedDict()

    def available(self, scope: BucketScope, now: float) -> float:
        while self._buckets:
            oldest = next(iter(self._buckets.values()))[0]
            if now - oldest < self._refill_time:
                break
            self._buckets.popitem(last=False)

        last, tokens = self._buckets.get(scope, (now, float(self._burst)))
        return min(self._burst, tokens + (now - last) * self._rate)

    def retry_after(self, tokens: float) -> int:
        return min(60, ceil(max(0.0, 1 - tokens) / self._rate))

    def charge(self, scope: BucketScope, now: float, tokens: float) -> None:
        self._buckets[scope] = (now, tokens - 1)
        self._buckets.move_to_end(scope)


class IngestQuota:
    def __init__(
        self, settings: IngestQuotaSettings, *, clock: Callable[[], float] = monotonic
    ) -> None:
        self._clock = clock
        self._projects = _TokenBucket(settings.burst, settings.per_minute)
        self._keys = _TokenBucket(settings.key_burst, settings.key_per_minute)

    def take(self, project_id: UUID, key_id: str) -> int | None:
        """Consume one token from both buckets or return a retry delay in seconds."""
        now = self._clock()
        key_scope = (project_id, key_id)
        project_tokens = self._projects.available(project_id, now)
        key_tokens = self._keys.available(key_scope, now)
        retry_after = max(
            self._projects.retry_after(project_tokens),
            self._keys.retry_after(key_tokens),
        )
        if retry_after:
            return retry_after
        self._projects.charge(project_id, now, project_tokens)
        self._keys.charge(key_scope, now, key_tokens)
        return None
