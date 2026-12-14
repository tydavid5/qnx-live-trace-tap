"""Small statistics helpers for dispatch-latency samples.

All latencies are floats in microseconds unless stated otherwise.
Percentiles use the nearest-rank method, the same definition used by
common latency tooling: pN is the value at rank ceil(N/100 * count).
"""

import math


def percentile(values, pct):
    """Nearest-rank percentile of a non-empty list of numbers."""
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(pct / 100.0 * len(ordered))
    rank = max(1, min(rank, len(ordered)))
    return ordered[rank - 1]


class LatencyStats:
    """Running summary for one group of latency samples."""

    def __init__(self):
        self.samples = []

    def add(self, value):
        self.samples.append(float(value))

    @property
    def count(self):
        return len(self.samples)

    def summary(self):
        """Return a dict with count, min, max, mean, p50, p95, p99."""
        if not self.samples:
            return {
                "count": 0,
                "min_us": None,
                "max_us": None,
                "mean_us": None,
                "p50_us": None,
                "p95_us": None,
                "p99_us": None,
            }
        return {
            "count": len(self.samples),
            "min_us": min(self.samples),
            "max_us": max(self.samples),
            "mean_us": sum(self.samples) / len(self.samples),
            "p50_us": percentile(self.samples, 50),
            "p95_us": percentile(self.samples, 95),
            "p99_us": percentile(self.samples, 99),
        }
