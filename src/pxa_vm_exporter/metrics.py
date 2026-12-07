"""Small helper to accumulate metric families for one scrape."""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
    Metric,
)
from prometheus_client.utils import floatToGoString


def fmt_le(value: float) -> str:
    return "+Inf" if math.isinf(value) else floatToGoString(value)


class MetricSet:
    def __init__(self) -> None:
        self._fams: dict[str, tuple[Metric, tuple[str, ...]]] = {}

    def _family(self, cls, name: str, doc: str, labels: tuple[str, ...]) -> Metric:
        existing = self._fams.get(name)
        if existing is not None:
            fam, lnames = existing
            if lnames != labels:
                raise ValueError(f"label mismatch for {name}: {lnames} vs {labels}")
            return fam
        fam = cls(name, doc, labels=list(labels))
        self._fams[name] = (fam, labels)
        return fam

    def gauge(self, name: str, doc: str, labels: Mapping[str, str], value: float) -> None:
        keys = tuple(labels)
        self._family(GaugeMetricFamily, name, doc, keys).add_metric([labels[k] for k in keys], value)

    def counter(self, name: str, doc: str, labels: Mapping[str, str], value: float) -> None:
        keys = tuple(labels)
        self._family(CounterMetricFamily, name, doc, keys).add_metric([labels[k] for k in keys], value)

    def histogram(
        self,
        name: str,
        doc: str,
        labels: Mapping[str, str],
        buckets: Iterable[tuple[float, float]],
        sum_value: float,
    ) -> None:
        """buckets: (upper_bound, cumulative_count) pairs; +Inf must be last."""
        keys = tuple(labels)
        fam = self._family(HistogramMetricFamily, name, doc, keys)
        fam.add_metric([labels[k] for k in keys], [(fmt_le(le), c) for le, c in buckets], sum_value)

    def families(self) -> list[Metric]:
        return [f for f, _ in self._fams.values()]

    def has(self, name: str) -> bool:
        return name in self._fams


class StaticCollector:
    """prometheus_client collector that returns a precomputed list of families."""

    def __init__(self, families: list[Metric]) -> None:
        self._families = families

    def collect(self):
        return iter(self._families)

    def describe(self):
        return []
