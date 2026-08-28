"""Observability: structured logging, counters, and latency histograms.

Module role
-----------
Implements the metric surface required by plan section 32.  The registry is
deliberately dependency-free (no Prometheus/OTel import) so the core compiler
stays embeddable; exporters belong at the integration boundary
(plan section 35).

Concurrency
-----------
The registry is mutated from the asyncio event loop and from worker threads, so
every mutation is guarded by a :class:`threading.Lock`.  Contention is
negligible because updates are O(1) integer/float operations.

Determinism
-----------
Metrics are *volatile* by definition (they contain wall-clock latencies).  They
are written to the build report, never into published Markdown artifacts, so
they cannot break invariant INV-11.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

__all__ = ["METRIC_NAMES", "LatencySummary", "MetricsRegistry", "configure_logging", "get_logger"]

#: Canonical metric names emitted by a complete run (plan section 32).
METRIC_NAMES: tuple[str, ...] = (
    "pages_discovered",
    "pages_fetched",
    "pages_reused",
    "pages_rendered_browser",
    "pages_from_markdown",
    "pages_failed",
    "backpressure_events",
    "bytes_downloaded",
    "dom_nodes_captured",
    "nodes_normalized",
    "nodes_media_referenced",
    "nodes_raw_preserved",
    "nodes_rejected",
    "silent_drop_count",
    "links_discovered",
    "unique_links",
    "duplicate_pages",
    "near_duplicate_candidates",
    "markdown_bytes_written",
)

#: Latency series recorded per phase (milliseconds).
_LATENCY_SERIES: tuple[str, ...] = (
    "fetch_latency",
    "parse_latency",
    "extract_latency",
    "serialize_latency",
    "end_to_end_page_latency",
)

_LOGGER_NAME = "llmstxt_builder"


@dataclass(frozen=True, slots=True)
class LatencySummary:
    """Order statistics for one latency series, in milliseconds."""

    count: int
    total_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float

    def to_dict(self) -> dict[str, float | int]:
        """Return a JSON-ready mapping."""
        return {
            "count": self.count,
            "total_ms": round(self.total_ms, 3),
            "p50_ms": round(self.p50_ms, 3),
            "p95_ms": round(self.p95_ms, 3),
            "max_ms": round(self.max_ms, 3),
        }


@dataclass(slots=True)
class MetricsRegistry:
    """Thread-safe counter and latency registry for a single build run."""

    counters: dict[str, int] = field(default_factory=dict)
    _latencies: dict[str, list[float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        for name in METRIC_NAMES:
            self.counters.setdefault(name, 0)

    # -- counters ---------------------------------------------------------- #

    def increment(self, name: str, amount: int = 1) -> None:
        """Add ``amount`` to counter ``name`` (created on first use)."""
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + amount

    def absorb(self, counters: Mapping[str, int]) -> None:
        """Fold a mapping of counter deltas into the registry."""
        with self._lock:
            for name, amount in counters.items():
                self.counters[name] = self.counters.get(name, 0) + int(amount)

    def value(self, name: str) -> int:
        """Return the current value of counter ``name``."""
        with self._lock:
            return self.counters.get(name, 0)

    # -- latencies --------------------------------------------------------- #

    def observe(self, series: str, milliseconds: float) -> None:
        """Record one latency sample."""
        with self._lock:
            self._latencies.setdefault(series, []).append(milliseconds)

    @contextmanager
    def timer(self, series: str) -> Iterator[None]:
        """Context manager recording elapsed wall-clock time into ``series``."""
        started = time.perf_counter()
        try:
            yield
        finally:
            self.observe(series, (time.perf_counter() - started) * 1000.0)

    def summarize(self, series: str) -> LatencySummary:
        """Return order statistics for ``series`` (zeroed when never observed)."""
        with self._lock:
            samples = sorted(self._latencies.get(series, ()))
        if not samples:
            return LatencySummary(0, 0.0, 0.0, 0.0, 0.0)
        return LatencySummary(
            count=len(samples),
            total_ms=sum(samples),
            p50_ms=_quantile(samples, 0.50),
            p95_ms=_quantile(samples, 0.95),
            max_ms=samples[-1],
        )

    # -- reporting --------------------------------------------------------- #

    def snapshot(self) -> dict[str, Any]:
        """Return the full metric surface as a JSON-ready mapping."""
        with self._lock:
            counters = dict(sorted(self.counters.items()))
        latencies = {name: self.summarize(name).to_dict() for name in _LATENCY_SERIES}
        return {"counters": counters, "latencies": latencies}


def _quantile(sorted_samples: list[float], q: float) -> float:
    """Return the ``q`` quantile using nearest-rank on a pre-sorted list."""
    if not sorted_samples:
        return 0.0
    rank = max(0, min(len(sorted_samples) - 1, int(round(q * (len(sorted_samples) - 1)))))
    return sorted_samples[rank]


class _JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON for machine ingestion."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "context", None)
        if isinstance(extra, Mapping):
            payload["context"] = dict(extra)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(level: str = "INFO", *, json_output: bool = False) -> None:
    """Install a single stderr handler for the package logger.

    Repeated calls replace the handler rather than stacking duplicates.
    """
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(
        _JsonFormatter() if json_output else logging.Formatter("%(levelname)-7s %(name)s: %(message)s")
    )
    logger.addHandler(handler)


def get_logger(suffix: str = "") -> logging.Logger:
    """Return the package logger, optionally a dotted child logger."""
    return logging.getLogger(f"{_LOGGER_NAME}.{suffix}" if suffix else _LOGGER_NAME)
