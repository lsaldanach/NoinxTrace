"""Per-project concurrency share for expensive reads.

One in-process counter per project, checked and changed without awaiting, so on
one event loop an admission is atomic. A project at its limit is refused at once
rather than queued, so a busy project cannot hold workers or database
connections that a quiet project needs. Entries exist only while a request is in
flight, which bounds the table by the requests running now.

The share is per worker process. With several workers the project's total is the
limit times the worker count.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID


class ProjectBusy(Exception):
    """The project already has its share of reads in flight."""


class ProjectReadLimiter:
    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._active: dict[UUID, int] = {}

    @contextmanager
    def slot(self, project_id: UUID) -> Iterator[None]:
        """Hold one share for the block. Raises ProjectBusy before the block runs."""
        used = self._active.get(project_id, 0)
        if used >= self._limit:
            raise ProjectBusy
        self._active[project_id] = used + 1
        try:
            yield
        finally:
            remaining = self._active[project_id] - 1
            if remaining:
                self._active[project_id] = remaining
            else:
                del self._active[project_id]

    def in_flight(self, project_id: UUID) -> int:
        return self._active.get(project_id, 0)

    def tracked_projects(self) -> int:
        return len(self._active)


class KeyedLimiter[Key]:
    """The same in-flight share, keyed by any hashable scope such as actor and project."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._active: dict[Key, int] = {}

    @contextmanager
    def slot(self, key: Key) -> Iterator[None]:
        used = self._active.get(key, 0)
        if used >= self._limit:
            raise ProjectBusy
        self._active[key] = used + 1
        try:
            yield
        finally:
            remaining = self._active[key] - 1
            if remaining:
                self._active[key] = remaining
            else:
                del self._active[key]

    def tracked(self) -> int:
        return len(self._active)
