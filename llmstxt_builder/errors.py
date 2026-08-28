"""Exception hierarchy for the llms.txt builder.

Module role
-----------
Single, flat, documented error taxonomy.  Every failure raised by this package
derives from :class:`LlmsTxtBuilderError`, so an embedding application can trap
the whole subsystem with one ``except`` clause while still discriminating on
specific conditions.

Design rules
------------
* No exception carries a formatted, user-facing sentence only; each carries the
  machine-readable operands (URI, node identity, reason) needed by
  :mod:`llmstxt_builder.validate` and by structured logging.
* Errors that abort a build (gate failures) are distinct from errors that
  degrade a single page (recoverable), because the pipeline reacts differently:
  a recoverable error is recorded in page diagnostics, a gate failure fails the
  build (plan section 24).
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "LlmsTxtBuilderError",
    "ConfigurationError",
    "AcquisitionError",
    "TransportUnavailableError",
    "ParseError",
    "ExtractionError",
    "SerializationError",
    "PathCollisionError",
    "ValidationGateError",
    "DeterminismError",
]


class LlmsTxtBuilderError(Exception):
    """Base class for every error raised by this package."""

    def __init__(self, message: str, /, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = dict(context)

    def __str__(self) -> str:  # pragma: no cover - trivial formatting
        if not self.context:
            return self.message
        rendered = ", ".join(f"{key}={value!r}" for key, value in sorted(self.context.items()))
        return f"{self.message} ({rendered})"


# --------------------------------------------------------------------------- #
# Recoverable, page-scoped conditions
# --------------------------------------------------------------------------- #


class ConfigurationError(LlmsTxtBuilderError):
    """The supplied configuration is structurally invalid or self-contradictory."""


class AcquisitionError(LlmsTxtBuilderError):
    """A resource could not be acquired from any configured tier."""


class TransportUnavailableError(AcquisitionError):
    """A required acquisition backend (HTTP client, browser) is not installed."""


class ParseError(LlmsTxtBuilderError):
    """The response body could not be decoded or turned into a DOM."""


class ExtractionError(LlmsTxtBuilderError):
    """A DOM node could not be turned into an IR node.

    Raised only for programming faults; ordinary per-node failures are recorded
    as ``REJECTED_WITH_REASON`` diagnostics instead of raised (invariant INV-02).
    """


class SerializationError(LlmsTxtBuilderError):
    """A page IR could not be rendered to Markdown."""


class PathCollisionError(SerializationError):
    """Two distinct canonical pages mapped to the same output path."""


# --------------------------------------------------------------------------- #
# Build-scoped gate failures
# --------------------------------------------------------------------------- #


class ValidationGateError(LlmsTxtBuilderError):
    """A build-blocking validation gate failed (plan section 24)."""

    def __init__(self, message: str, /, failures: list[str] | None = None, **context: Any) -> None:
        super().__init__(message, **context)
        self.failures: list[str] = list(failures or ())


class DeterminismError(ValidationGateError):
    """A repeated build produced different content for identical input."""
