"""Nearest-rank percentiles that stay silent when the sample is too small."""

import math
import statistics

# A percentile is published only when about ten samples lie beyond it.
MIN_SAMPLES = {50: 20, 95: 200, 99: 1000}


def percentile(values, p: float) -> float:
    """Nearest-rank percentile of a non-empty sequence."""
    if not values or not 0 < p <= 100:
        raise ValueError("need values and 0 < p <= 100")
    ordered = sorted(values)
    return ordered[math.ceil(p * len(ordered) / 100) - 1]


def summarize(values, *, scale: float = 1.0) -> dict:
    """``n``, the publishable percentiles and the maximum, divided by ``scale``."""
    result: dict = {"n": len(values)}
    for p, needed in MIN_SAMPLES.items():
        enough = len(values) >= needed
        result[f"p{p}"] = round(percentile(values, p) / scale, 3) if enough else None
    result["max"] = round(max(values) / scale, 3) if values else None
    return result


def spread(values) -> dict:
    """Median and range of one figure across repetitions, ignoring missing ones."""
    present = [value for value in values if value is not None]
    if not present:
        return {"median": None, "min": None, "max": None}
    return {
        "median": round(statistics.median(present), 3),
        "min": min(present),
        "max": max(present),
    }
