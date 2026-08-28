"""Canonical Page Intermediate Representation (PageIR) and its value types.

Module role
-----------
Implements plan section 4.  The PageIR is the single contract between the
extraction stage and every downstream consumer (serializer, link-map builder,
duplicate detector, validator, agent adapter).  Direct ``DOM -> Markdown``
conversion is rejected by design because it fuses parsing, structural
interpretation, provenance and serialization into one irreversible pass.

Invariants realised here
------------------------
INV-01  ``PageIR.page_id`` is a deterministic function of the canonical URI.
INV-02  Every :class:`IRNode` carries exactly one :class:`PreservationState`.
INV-03  Nothing in this module deletes nodes; it only classifies them.
INV-11  Every ``to_dict`` emits deterministically ordered keys.

Serialization note
------------------
``to_dict`` output is the wire format used by the build manifest, the ``inspect``
CLI subcommand and the golden-corpus tests.  Keys are sorted and every optional
value is emitted explicitly so that byte-level diffs stay meaningful.
"""

from __future__ import annotations

import enum
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "PreservationState",
    "NodeKind",
    "RegionRole",
    "MediaKind",
    "IRNode",
    "MediaRecord",
    "LinkRecord",
    "FetchMetadata",
    "DocumentMetadata",
    "Provenance",
    "Diagnostics",
    "PageIR",
    "CONTENT_NODE_KINDS",
]


class PreservationState(enum.Enum):
    """Terminal state of a captured, content-bearing node (plan section 0.3).

    Dropping a captured content-bearing node without assigning one of these
    states is a build failure (invariant INV-02).
    """

    NORMALIZED = "NORMALIZED"
    MEDIA_REFERENCED = "MEDIA_REFERENCED"
    RAW_PRESERVED = "RAW_PRESERVED"
    REJECTED_WITH_REASON = "REJECTED_WITH_REASON"


class NodeKind(enum.Enum):
    """Structural family of an IR node.

    The set is closed for *representation* purposes but open for *input*: any
    DOM element that matches no specialised family becomes
    :attr:`UNKNOWN_ELEMENT` and is preserved generically (invariant INV-10).
    """

    DOCUMENT = "document"
    REGION = "region"
    CONTAINER = "container"
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    TEXT = "text"
    INLINE = "inline"
    LINE_BREAK = "line_break"
    THEMATIC_BREAK = "thematic_break"
    LIST = "list"
    LIST_ITEM = "list_item"
    DEFINITION_LIST = "definition_list"
    DEFINITION_TERM = "definition_term"
    DEFINITION_DETAIL = "definition_detail"
    BLOCKQUOTE = "blockquote"
    CODE_BLOCK = "code_block"
    CODE_INLINE = "code_inline"
    TABLE = "table"
    TABLE_SECTION = "table_section"
    TABLE_ROW = "table_row"
    TABLE_CELL = "table_cell"
    TABLE_CAPTION = "table_caption"
    FIGURE = "figure"
    FIGURE_CAPTION = "figure_caption"
    DETAILS = "details"
    SUMMARY = "summary"
    LINK = "link"
    MEDIA = "media"
    EMBED = "embed"
    MATH = "math"
    FORM_CONTROL = "form_control"
    STRUCTURED_DATA = "structured_data"
    UNKNOWN_ELEMENT = "unknown_element"
    RAW = "raw"
    COMMENT = "comment"


#: Node kinds that count towards loss accounting (plan section 23).  Comments and
#: structured-data payloads are captured but excluded from content parity because
#: they are not rendered as page prose.
CONTENT_NODE_KINDS: frozenset[NodeKind] = frozenset(
    kind for kind in NodeKind if kind not in {NodeKind.DOCUMENT, NodeKind.COMMENT}
)


class RegionRole(enum.Enum):
    """Semantic page region retained instead of discarded (plan section 12)."""

    BANNER = "banner"
    NAVIGATION = "navigation"
    MAIN = "main"
    ARTICLE = "article"
    COMPLEMENTARY = "complementary"
    CONTENTINFO = "contentinfo"
    SEARCH = "search"
    FORM = "form"
    DIALOG = "dialog"
    REGION = "region"
    UNSPECIFIED = "unspecified"


class MediaKind(enum.Enum):
    """Media family of a :class:`MediaRecord` (plan section 10)."""

    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    EMBED = "embed"
    OBJECT = "object"
    CANVAS = "canvas"
    VECTOR = "vector"


# --------------------------------------------------------------------------- #
# Node
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class IRNode:
    """One captured DOM node in canonical intermediate form.

    Attributes
    ----------
    node_id:
        Deterministic identity ``n<source_order>``; stable across runs for
        identical input (invariant INV-11).
    kind:
        Structural family driving serializer dispatch.
    tag_name:
        Original lower-cased tag, retained even for unknown elements so custom
        elements survive round-trips (invariant INV-10).
    attributes:
        Filtered attribute map.  Ordering is normalised at construction time.
    text:
        Verbatim text payload for text-bearing nodes; ``""`` for containers.
    children:
        Ordered child nodes; document order is the serialization order.
    source_xpath:
        Positional XPath of the originating DOM node, used for provenance and
        for the ``inspect`` debugging surface (plan section 30).
    source_order:
        Global preorder index; the primary deterministic sort key.
    semantic_role:
        Region role inherited from the nearest enclosing landmark.
    markdown_hint:
        Serializer directive (for example ``"verbatim"``, ``"gfm_table"``).
    preservation_state:
        Terminal accounting state (invariant INV-02).
    rejection_reason:
        Populated only for ``REJECTED_WITH_REASON``.
    """

    node_id: str
    kind: NodeKind
    tag_name: str
    source_order: int
    source_xpath: str
    preservation_state: PreservationState
    attributes: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list[IRNode] = field(default_factory=list)
    semantic_role: RegionRole = RegionRole.UNSPECIFIED
    markdown_hint: str = ""
    rejection_reason: str = ""
    media_id: str = ""

    def walk(self) -> Iterator[IRNode]:
        """Yield this node and its descendants in document order, iteratively.

        An explicit stack is used rather than recursion so that pathological DOM
        depth cannot raise ``RecursionError`` (plan section 8.2).
        """
        stack: list[IRNode] = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))

    def text_content(self) -> str:
        """Return concatenated descendant text in document order."""
        return "".join(node.text for node in self.walk() if node.text)

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "node_id": self.node_id,
            "kind": self.kind.value,
            "tag_name": self.tag_name,
            "attributes": dict(sorted(self.attributes.items())),
            "text": self.text,
            "children": [child.to_dict() for child in self.children],
            "source_xpath": self.source_xpath,
            "source_order": self.source_order,
            "semantic_role": self.semantic_role.value,
            "markdown_hint": self.markdown_hint,
            "preservation_state": self.preservation_state.value,
            "rejection_reason": self.rejection_reason,
            "media_id": self.media_id,
        }


# --------------------------------------------------------------------------- #
# Side tables
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class MediaRecord:
    """Explicit media descriptor satisfying invariant INV-08.

    Every attribute present on the capture surface is retained; nothing is
    inferred.  ``sources`` and ``tracks`` hold the child ``<source>``/``<track>``
    descriptors of ``<audio>``/``<video>``/``<picture>`` elements.
    """

    media_id: str
    kind: MediaKind
    tag_name: str
    src: str = ""
    resolved_src: str = ""
    alt: str = ""
    title: str = ""
    width: str = ""
    height: str = ""
    mime_type: str = ""
    poster: str = ""
    accessible_label: str = ""
    attributes: dict[str, str] = field(default_factory=dict)
    sources: list[dict[str, str]] = field(default_factory=list)
    tracks: list[dict[str, str]] = field(default_factory=list)
    source_xpath: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "media_id": self.media_id,
            "kind": self.kind.value,
            "tag_name": self.tag_name,
            "src": self.src,
            "resolved_src": self.resolved_src,
            "alt": self.alt,
            "title": self.title,
            "width": self.width,
            "height": self.height,
            "mime_type": self.mime_type,
            "poster": self.poster,
            "accessible_label": self.accessible_label,
            "attributes": dict(sorted(self.attributes.items())),
            "sources": [dict(sorted(item.items())) for item in self.sources],
            "tracks": [dict(sorted(item.items())) for item in self.tracks],
            "source_xpath": self.source_xpath,
        }


@dataclass(slots=True)
class LinkRecord:
    """One directed edge of the site graph (plan section 18)."""

    source_page_id: str
    target_uri: str
    resolved_uri: str
    anchor_text: str
    rel: str = ""
    source_region: RegionRole = RegionRole.UNSPECIFIED
    source_xpath: str = ""
    target_page_id: str = ""
    is_internal: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "source_page_id": self.source_page_id,
            "target_uri": self.target_uri,
            "resolved_uri": self.resolved_uri,
            "target_page_id": self.target_page_id,
            "anchor_text": self.anchor_text,
            "rel": self.rel,
            "source_region": self.source_region.value,
            "source_xpath": self.source_xpath,
            "is_internal": self.is_internal,
        }


@dataclass(slots=True)
class FetchMetadata:
    """Acquisition facts for one page (plan section 6)."""

    source_uri: str
    final_uri: str = ""
    status_code: int = 0
    content_type: str = ""
    charset: str = ""
    tier: str = ""
    from_cache: bool = False
    byte_length: int = 0
    etag: str = ""
    last_modified: str = ""
    fetched_at: str = ""
    elapsed_ms: float = 0.0
    headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "source_uri": self.source_uri,
            "final_uri": self.final_uri,
            "status_code": self.status_code,
            "content_type": self.content_type,
            "charset": self.charset,
            "tier": self.tier,
            "from_cache": self.from_cache,
            "byte_length": self.byte_length,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "fetched_at": self.fetched_at,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "headers": dict(sorted(self.headers.items())),
        }


@dataclass(slots=True)
class DocumentMetadata:
    """Head-level document facts (plan section 9.7)."""

    title: str = ""
    lang: str = ""
    description: str = ""
    canonical_link: str = ""
    base_href: str = ""
    robots: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    opengraph: dict[str, str] = field(default_factory=dict)
    alternate_markdown: str = ""
    described_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "title": self.title,
            "lang": self.lang,
            "description": self.description,
            "canonical_link": self.canonical_link,
            "base_href": self.base_href,
            "robots": self.robots,
            "meta": dict(sorted(self.meta.items())),
            "opengraph": dict(sorted(self.opengraph.items())),
            "alternate_markdown": self.alternate_markdown,
            "described_by": self.described_by,
        }


@dataclass(slots=True)
class Provenance:
    """Reproducibility descriptor written into every artifact."""

    builder_version: str
    parser_profile: str
    config_fingerprint: str
    ruleset_version: str
    captured_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "builder_version": self.builder_version,
            "parser_profile": self.parser_profile,
            "config_fingerprint": self.config_fingerprint,
            "ruleset_version": self.ruleset_version,
            "captured_at": self.captured_at,
        }


@dataclass(slots=True)
class Diagnostics:
    """Per-page loss accounting ledger (plan section 23).

    ``inventory`` holds DOM-side counts (headings, lists, links, media, tables,
    math) used for parity assertions against the serialized document.
    """

    captured_content_nodes: int = 0
    normalized_nodes: int = 0
    media_referenced_nodes: int = 0
    raw_preserved_nodes: int = 0
    rejected_nodes: int = 0
    inventory: dict[str, int] = field(default_factory=dict)
    rejections: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def accounted_nodes(self) -> int:
        """Sum of the four terminal preservation states."""
        return (
            self.normalized_nodes
            + self.media_referenced_nodes
            + self.raw_preserved_nodes
            + self.rejected_nodes
        )

    @property
    def silent_drop_count(self) -> int:
        """Captured nodes with no terminal state; must be zero (INV-02)."""
        return self.captured_content_nodes - self.accounted_nodes

    def record_rejection(self, node_id: str, xpath: str, tag_name: str, reason: str) -> None:
        """Append one rejection with full node identity."""
        self.rejections.append(
            {"node_id": node_id, "source_xpath": xpath, "tag_name": tag_name, "reason": reason}
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping."""
        return {
            "captured_content_nodes": self.captured_content_nodes,
            "normalized_nodes": self.normalized_nodes,
            "media_referenced_nodes": self.media_referenced_nodes,
            "raw_preserved_nodes": self.raw_preserved_nodes,
            "rejected_nodes": self.rejected_nodes,
            "accounted_nodes": self.accounted_nodes,
            "silent_drop_count": self.silent_drop_count,
            "inventory": dict(sorted(self.inventory.items())),
            "rejections": self.rejections,
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class PageIR:
    """Canonical intermediate representation of exactly one captured page."""

    page_id: str
    source_uri: str
    canonical_uri: str
    fetch_metadata: FetchMetadata
    document_metadata: DocumentMetadata
    provenance: Provenance
    root: IRNode
    outgoing_links: list[LinkRecord] = field(default_factory=list)
    media: list[MediaRecord] = field(default_factory=list)
    structured_data: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    content_hash: str = ""
    structure_hash: str = ""
    template_fingerprints: dict[str, str] = field(default_factory=dict)
    output_path: str = ""

    @property
    def title(self) -> str:
        """Best available page title, falling back to the first H1 then the URI."""
        if self.document_metadata.title:
            return self.document_metadata.title
        for node in self.root.walk():
            if node.kind is NodeKind.HEADING and node.attributes.get("level") == "1":
                text = node.text_content().strip()
                if text:
                    return text
        return self.canonical_uri

    def nodes(self) -> Iterator[IRNode]:
        """Yield every node in document order."""
        return self.root.walk()

    def to_dict(self, *, include_nodes: bool = True) -> dict[str, Any]:
        """Return a deterministic, JSON-ready mapping.

        Parameters
        ----------
        include_nodes:
            When ``False`` the node tree is omitted, producing the compact form
            used by the build manifest.
        """
        payload: dict[str, Any] = {
            "page_id": self.page_id,
            "source_uri": self.source_uri,
            "canonical_uri": self.canonical_uri,
            "output_path": self.output_path,
            "content_hash": self.content_hash,
            "structure_hash": self.structure_hash,
            "fetch_metadata": self.fetch_metadata.to_dict(),
            "document_metadata": self.document_metadata.to_dict(),
            "provenance": self.provenance.to_dict(),
            "outgoing_links": [link.to_dict() for link in self.outgoing_links],
            "media": [record.to_dict() for record in self.media],
            "structured_data": self.structured_data,
            "template_fingerprints": dict(sorted(self.template_fingerprints.items())),
            "diagnostics": self.diagnostics.to_dict(),
        }
        if include_nodes:
            payload["root"] = self.root.to_dict()
        return payload
