"""Validation gates: loss accounting, parity, structure, links, determinism.

Module role
-----------
Implements plan sections 23 and 24.  Validation is what turns this pipeline from
a converter into a **build gate**: an artifact set that fails any mandatory check
is never published, so a regression cannot quietly ship a lossy corpus.

Check taxonomy
--------------
``accounting``   every captured content node reached a terminal state (INV-02)
``parity``       the serialized document contains every semantic element the DOM
                 walk counted -- the differential test of plan section 33
``structure``    the Markdown and ``llms.txt`` documents are well formed
``paths``        no two canonical pages resolve to one output path (INV-01)
``links``        every internal link resolves to a published artifact
``determinism``  re-serialisation is byte-identical (INV-11)

Every failure carries the page identity and the operands that produced it, so a
CI log is actionable without re-running the build locally.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .config import BuilderConfig
from .governance import check_agent_readiness, check_webflow_constraints
from .linkmap import LinkGraph
from .model import PageIR
from .serialize import MarkdownSerializer, SerializedPage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Mapping, Sequence

__all__ = ["ValidationReport", "Validator"]

#: Inventory keys whose DOM count must be fully represented in the output.
#: Deficits here mean content was counted at capture time and then lost during
#: serialization, which is exactly the failure mode this project exists to
#: prevent.
STRICT_PARITY_KEYS: frozenset[str] = frozenset(
    {
        "headings", "heading_h1", "heading_h2", "heading_h3", "heading_h4", "heading_h5",
        "heading_h6", "lists", "list_items", "tables", "code_blocks", "math", "links",
        "media_image", "media_audio", "media_video", "media_embed", "unknown_elements",
        "structured_data_blocks",
    }
)

#: Front-matter keys excluded from determinism comparison (documented volatility).
VOLATILE_FIELDS: frozenset[str] = frozenset({"captured_at"})

_FRONT_MATTER = re.compile(r"\A---\n(?P<body>.*?)\n---\n", re.DOTALL)
_H1 = re.compile(r"^#\s+\S", re.MULTILINE)
#: The agent profile carries the title in front matter rather than a synthetic H1.
_FRONT_MATTER_TITLE = re.compile(r"\A---\n(?:.*\n)*?title:\s*\S", re.MULTILINE)
_LLMS_LINK_ITEM = re.compile(r"^-\s+\[[^\]]+\]\([^)]+\)")
_FENCE = re.compile(r"^(`{3,})", re.MULTILINE)


@dataclass(slots=True)
class ValidationReport:
    """Aggregated outcome of every gate that ran."""

    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Return whether the build may be published."""
        return not self.failures

    def fail(self, message: str) -> None:
        """Record a build-blocking failure."""
        self.failures.append(message)

    def warn(self, message: str) -> None:
        """Record a non-blocking observation."""
        self.warnings.append(message)

    def passed(self, name: str, amount: int = 1) -> None:
        """Record ``amount`` successful evaluations of check ``name``."""
        self.checks[name] = self.checks.get(name, 0) + amount

    def merge(self, other: ValidationReport) -> None:
        """Fold another report into this one."""
        self.failures.extend(other.failures)
        self.warnings.extend(other.warnings)
        for name, count in other.checks.items():
            self.checks[name] = self.checks.get(name, 0) + count

    def to_dict(self) -> dict[str, object]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "ok": self.ok,
            "failures": list(self.failures),
            "warnings": list(self.warnings),
            "checks": dict(sorted(self.checks.items())),
        }


class Validator:
    """Runs every configured gate over a completed build."""

    def __init__(self, config: BuilderConfig) -> None:
        self._config = config
        self._policy = config.validation

    # ------------------------------------------------------------------ #
    # Page-level gates
    # ------------------------------------------------------------------ #

    def validate_page(self, page: PageIR, rendered: SerializedPage) -> ValidationReport:
        """Run accounting, parity and Markdown-structure gates for one page."""
        report = ValidationReport()
        self._check_accounting(page, report)
        self._check_parity(page, rendered, report)
        self._check_markdown(page, rendered.markdown, report)
        return report

    def _check_accounting(self, page: PageIR, report: ValidationReport) -> None:
        """Assert that captured nodes equal accounted nodes (INV-02)."""
        diagnostics = page.diagnostics
        if diagnostics.silent_drop_count != 0:
            message = (
                f"{page.canonical_uri}: silent_drop_count={diagnostics.silent_drop_count} "
                f"(captured={diagnostics.captured_content_nodes}, "
                f"accounted={diagnostics.accounted_nodes})"
            )
            if self._policy.fail_on_silent_drop:
                report.fail(message)
            else:
                report.warn(message)
            return
        report.passed("accounting")

    def _check_parity(self, page: PageIR, rendered: SerializedPage, report: ValidationReport) -> None:
        """Compare the captured semantic inventory with the serialized one."""
        captured = page.diagnostics.inventory
        emitted = rendered.inventory
        for key in sorted(STRICT_PARITY_KEYS):
            expected = captured.get(key, 0)
            actual = emitted.get(key, 0)
            if actual >= expected:
                continue
            message = f"{page.canonical_uri}: parity deficit for {key}: captured={expected}, serialized={actual}"
            if self._policy.fail_on_parity_mismatch:
                report.fail(message)
            else:
                report.warn(message)
        report.passed("parity")

    def _check_markdown(self, page: PageIR, markdown: str, report: ValidationReport) -> None:
        """Assert basic Markdown well-formedness and extension-tag balance."""
        if self._config.output.include_front_matter and not _FRONT_MATTER.match(markdown):
            report.fail(f"{page.canonical_uri}: missing or malformed YAML front matter")
        if not _H1.search(markdown) and not _FRONT_MATTER_TITLE.search(markdown):
            report.fail(f"{page.canonical_uri}: rendered document states no title")
        for tag in ("region", "raw-html", "dom:element", "link-map", "page-metadata"):
            opened = len(re.findall(rf"<{re.escape(tag)}(?=[\s>/])", markdown))
            self_closed = len(re.findall(rf"<{re.escape(tag)}(?=[\s>/])[^>]*/>", markdown))
            closed = markdown.count(f"</{tag}>")
            if opened - self_closed != closed:
                report.warn(
                    f"{page.canonical_uri}: unbalanced <{tag}> extension tags "
                    f"(open={opened - self_closed}, close={closed})"
                )
        if len(_FENCE.findall(markdown)) % 2 != 0:
            report.warn(f"{page.canonical_uri}: odd number of code fences")
        report.passed("markdown_structure")

    # ------------------------------------------------------------------ #
    # Build-level gates
    # ------------------------------------------------------------------ #

    def validate_paths(self, pages: Sequence[PageIR]) -> ValidationReport:
        """Assert one-to-one canonical-URI to output-path mapping (INV-01)."""
        report = ValidationReport()
        owners: dict[str, str] = {}
        for page in pages:
            key = page.output_path.lower()
            previous = owners.get(key)
            if previous is not None and previous != page.canonical_uri:
                message = f"output path collision: {page.output_path} claimed by {previous} and {page.canonical_uri}"
                if self._policy.fail_on_path_collision:
                    report.fail(message)
                else:
                    report.warn(message)
            owners[key] = page.canonical_uri
        report.passed("paths", len(pages))
        return report

    def validate_links(self, graph: LinkGraph, published_paths: set[str]) -> ValidationReport:
        """Assert that every internal link resolves to a published artifact."""
        report = ValidationReport()
        broken = graph.broken_internal_links(published_paths)
        for source, target in broken:
            message = f"broken internal link from {source}: {target}"
            if self._policy.fail_on_broken_internal_link:
                report.fail(message)
            else:
                report.warn(message)
        report.passed("links", graph.edge_count)
        return report

    def validate_llms_txt(self, path: str, content: str) -> ValidationReport:
        """Assert conformance with the llms.txt document structure.

        Checks the structural requirements of the proposal: an H1 title as the
        only required section, optional blockquote summary, and H2 sections whose
        list items each carry a Markdown hyperlink.
        """
        report = ValidationReport()
        text = content.lstrip("﻿")
        lines = text.split("\n")
        first = next((line for line in lines if line.strip()), "")
        if self._policy.require_llms_txt_h1 and not first.startswith("# "):
            report.fail(f"{path}: first content line must be an H1 title")
        if text.count("\n# ") > 0:
            report.warn(f"{path}: more than one H1 heading")
        # Governance gates: the two rules whose absence causes real damage rather
        # than untidiness, plus Webflow's upload limits when that is the target.
        for finding in check_agent_readiness(content):
            message = f"{path}: {finding.code}: {finding.message}"
            if finding.code == "agent.rights-missing":
                if self._policy.require_content_rights:
                    report.fail(message)
                else:
                    report.warn(message)
            elif finding.blocking:
                report.fail(message)
            else:
                report.warn(message)
        if self._policy.webflow_constraints:
            for finding in check_webflow_constraints(
                content, published_url=self._policy.published_url
            ):
                message = f"{path}: {finding.code}: {finding.message}"
                report.fail(message) if finding.blocking else report.warn(message)
        report.passed("governance")

        in_section = False
        for number, line in enumerate(lines, start=1):
            if line.startswith("## "):
                in_section = True
                continue
            if in_section and line.startswith("-") and not _LLMS_LINK_ITEM.match(line):
                report.warn(f"{path}:{number}: list item without a Markdown hyperlink")
        report.passed("llms_txt_structure")
        return report

    def validate_determinism(
        self, pages: Sequence[PageIR], rendered: Mapping[str, SerializedPage]
    ) -> ValidationReport:
        """Re-serialise a sample and assert byte-identical output (INV-11).

        This catches the classic determinism leaks -- iteration order, object
        identity, incidental clock reads -- without paying for a full second
        build.  The pipeline's ``--check-determinism`` flag runs the heavier
        end-to-end comparison when required.
        """
        report = ValidationReport()
        if not self._policy.deterministic:
            return report
        # Sample from the pages whose IR was actually retained, not from the head
        # of the sorted list: the two sets differ, and intersecting them by
        # accident once let this gate pass while checking nothing at all.
        sample = [page for page in pages if page.page_id in rendered][
            : max(1, self._policy.determinism_sample)
        ]
        if not sample:
            report.warn(
                "determinism gate ran no comparisons: no rendered page was retained for replay"
            )
            return report
        serializer = MarkdownSerializer(self._config)
        for page in sample:
            replay = serializer.render(page)
            if _strip_volatile(replay.markdown) != _strip_volatile(rendered[page.page_id].markdown):
                report.fail(f"{page.canonical_uri}: re-serialisation is not byte-identical")
            else:
                report.passed("determinism")
        return report


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _strip_volatile(markdown: str) -> str:
    """Remove documented volatile front-matter fields before comparison."""
    return "\n".join(
        line
        for line in markdown.split("\n")
        if not any(line.startswith(f"{field_name}:") for field_name in VOLATILE_FIELDS)
    )
