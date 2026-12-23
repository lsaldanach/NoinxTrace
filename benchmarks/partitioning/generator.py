"""Seeded synthetic spans with project and time skew, in arrival order."""

import json
import random
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

from benchmarks import distributions

SEED = 41
END = datetime(2026, 6, 1, tzinfo=UTC)
PROJECTS = 8
DERIVED_SHARE = 0.3


class Span(NamedTuple):
    project_id: UUID
    span_id: UUID
    trace_id: UUID
    parent_span_id: UUID | None
    name: str
    kind: str
    status: str
    started_at: datetime
    duration_ns: int
    attributes: str
    body: str | None
    fingerprint: bytes
    arrival: datetime


def uuid(rng: random.Random) -> UUID:
    return UUID(int=rng.getrandbits(128), version=4)


def fingerprint(*values) -> bytes:
    return sha256(repr(values).encode()).digest()


def project_ids(seed: int = SEED) -> list[UUID]:
    rng = random.Random(f"{seed}:projects")
    return [uuid(rng) for _ in range(PROJECTS)]


def day_start(day: int, days: int) -> datetime:
    """Midnight that opens ``day``; day 0 is the oldest of the ``days`` retained."""
    return END - timedelta(days=days - day)


def make_span(rng, project_id, trace_id, parent, started_at, arrival=None) -> Span:
    span_id = uuid(rng)
    duration = int(rng.expovariate(1 / 8e8))
    body = None
    if rng.random() < DERIVED_SHARE:
        body = distributions.text(rng, 512)
    kind = rng.choice(("agent", "model", "tool", "retrieval", "custom"))
    status = "error" if rng.random() < 0.05 else "success"
    attributes = json.dumps(
        {"env": rng.choice(("dev", "prod")), "note": distributions.text(rng, 160)}
    )
    return Span(
        project_id,
        span_id,
        trace_id,
        parent,
        f"step-{rng.randrange(50)}",
        kind,
        status,
        started_at,
        duration,
        attributes,
        body,
        fingerprint(span_id, started_at, attributes, body, status),
        arrival or started_at,
    )


def spans(count: int, days: int, seed: int = SEED) -> list[Span]:
    """``count`` spans over ``days``, sorted by when the server would receive them.

    Project volume is Zipf-like, later days are busier, and afternoons peak.
    A span arrives after it ends: usually seconds later, 2% within two hours and
    0.5% within three days, so the heap is mostly but not fully in time order.
    """
    rng = random.Random(seed)
    projects = project_ids(seed)
    project_weights = [1 / (rank + 1) ** 1.2 for rank in range(PROJECTS)]
    day_weights = [1 + 2 * day / days for day in range(days)]
    result: list[Span] = []
    while len(result) < count:
        project = rng.choices(projects, project_weights)[0]
        day = rng.choices(range(days), day_weights)[0]
        start = day_start(day, days) + timedelta(
            seconds=rng.triangular(0, 86_000, 54_000)
        )
        trace_id, root = uuid(rng), None
        size = min(1 + int(rng.expovariate(1 / 6)), 40)
        for index in range(min(size, count - len(result))):
            started = start + timedelta(milliseconds=50 * index)
            span = make_span(rng, project, trace_id, root, started)
            draw = rng.random()
            if draw < 0.005:
                delay = rng.uniform(0, 3 * 86_400)
            elif draw < 0.025:
                delay = rng.uniform(0, 7200)
            else:
                delay = rng.expovariate(1 / 2)
            arrival = started + timedelta(seconds=span.duration_ns / 1e9 + delay)
            result.append(span._replace(arrival=arrival))
            root = root or span.span_id
    result.sort(key=lambda span: (span.arrival, span.span_id))
    return result


def batches(items: list[Span], size: int) -> list[list[Span]]:
    """Single-project batches, emitted in the order they fill up."""
    pending: dict[UUID, list[Span]] = {}
    result = []
    for span in items:
        batch = pending.setdefault(span.project_id, [])
        batch.append(span)
        if len(batch) == size:
            result.append(pending.pop(span.project_id))
    return result + list(pending.values())
