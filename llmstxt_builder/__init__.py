"""llmstxt-builder: a loss-accounted web-content-to-agent-document compiler.

The package transforms a URL set or a local site tree into a deterministic
Markdown mirror plus a standards-conformant ``llms.txt`` navigation index:

.. code-block:: text

    discovery -> acquisition -> DOM -> loss-accounted extraction -> PageIR
              -> deterministic Markdown -> docs/ mirror + llms.txt + link map
              -> validation gate -> publication

The differentiator is not the automation script; it is the **compiler**: every
captured content-bearing node ends in exactly one of four preservation states
(normalized, media-referenced, raw-preserved, rejected-with-reason), and a build
that cannot account for a node fails rather than silently shipping a lossy
corpus.

Quick start
-----------
.. code-block:: python

    from llmstxt_builder import BuilderConfig, Pipeline

    config = BuilderConfig.from_mapping(
        {"input": {"mode": "urls", "seeds": ["https://example.com/"]}}
    )
    result = Pipeline(config).run()
    print(result.ok, len(result.pages))
"""

from __future__ import annotations

__version__ = "1.0.0"

from .agent import Document, DocumentAdapter  # noqa: E402
from .config import BuilderConfig, load_config  # noqa: E402
from .errors import (  # noqa: E402
    ConfigurationError,
    LlmsTxtBuilderError,
    ValidationGateError,
)
from .extract import Extractor  # noqa: E402
from .governance import (  # noqa: E402
    Finding,
    Inventory,
    InventoryRow,
    Tier,
    check_agent_readiness,
    check_webflow_constraints,
    scan_for_injection,
)
from .model import IRNode, NodeKind, PageIR, PreservationState  # noqa: E402
from .pipeline import BuildResult, Pipeline, build  # noqa: E402
from .serialize import MarkdownSerializer, render_page  # noqa: E402
from .telemetry import MetricsRegistry, configure_logging  # noqa: E402
from .validate import ValidationReport, Validator  # noqa: E402

__all__ = [
    "__version__",
    "BuildResult",
    "BuilderConfig",
    "ConfigurationError",
    "Document",
    "DocumentAdapter",
    "Extractor",
    "Finding",
    "Inventory",
    "InventoryRow",
    "Tier",
    "check_agent_readiness",
    "check_webflow_constraints",
    "scan_for_injection",
    "IRNode",
    "LlmsTxtBuilderError",
    "MarkdownSerializer",
    "MetricsRegistry",
    "NodeKind",
    "PageIR",
    "Pipeline",
    "PreservationState",
    "ValidationGateError",
    "ValidationReport",
    "Validator",
    "build",
    "configure_logging",
    "load_config",
    "render_page",
]
