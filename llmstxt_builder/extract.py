"""Single-pass, loss-accounted DOM to PageIR extraction.

Module role
-----------
Implements plan sections 8 to 12.  This is the component that makes the whole
project defensible: a generic, deterministic, *accounted* traversal that cannot
silently drop content.

Design principle (plan section 8.1)
-----------------------------------
Extraction is **semantic dispatch with a generic fallback**, never a finite
``if tag == ...`` allow-list.  A tag the author has never seen -- a 2027 HTML
element, a framework custom element, a Web Component -- is classified by its
*content model* and preserved through the generic element or raw-fragment path
(invariants INV-03, INV-10).

Accounting contract (invariant INV-02)
--------------------------------------
Every captured content-bearing DOM node yields exactly one :class:`IRNode`
carrying exactly one :class:`PreservationState`.  Subtrees are subsumed only by
a node that preserves them verbatim (raw fragments) or excluded only by an
explicit, counted rule (``<script>``/``<style>``).  ``silent_drop_count`` is
therefore a derived quantity that must equal zero, and the validator treats a
non-zero value as a build failure.

Traversal (plan section 8.2)
----------------------------
Explicit ENTER/EXIT stack, never Python recursion: DOM depth is attacker- and
CMS-controlled, so a recursive walk is a latent ``RecursionError``.  Cost is
``O(N)`` time and ``O(H + K)`` space for ``N`` nodes, depth ``H`` and retained
output ``K``.  A Merkle digest is folded upward during the same pass, which
yields the structure hash and every region template fingerprint for free
(no second traversal).
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .config import BuilderConfig
from .dom import DomNode, NodeType, to_html
from .hashing import canonical_json, stable_digest, token_digest
from .model import (
    Diagnostics,
    DocumentMetadata,
    IRNode,
    LinkRecord,
    MediaKind,
    MediaRecord,
    NodeKind,
    PreservationState,
    RegionRole,
)
from .urlkit import resolve_url

__all__ = ["ExtractionResult", "Extractor", "RULESET_VERSION"]

#: Bumped whenever a classification rule changes; participates in build identity
#: so that a rule change correctly invalidates incremental artifacts.
RULESET_VERSION = "1.0.0"

# --------------------------------------------------------------------------- #
# Classification tables
# --------------------------------------------------------------------------- #

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

_REGION_TAGS: dict[str, RegionRole] = {
    "header": RegionRole.BANNER,
    "nav": RegionRole.NAVIGATION,
    "main": RegionRole.MAIN,
    "article": RegionRole.ARTICLE,
    "aside": RegionRole.COMPLEMENTARY,
    "footer": RegionRole.CONTENTINFO,
    "section": RegionRole.REGION,
    "dialog": RegionRole.DIALOG,
    "search": RegionRole.SEARCH,
    "form": RegionRole.FORM,
}

_ARIA_ROLE_MAP: dict[str, RegionRole] = {
    "banner": RegionRole.BANNER,
    "navigation": RegionRole.NAVIGATION,
    "main": RegionRole.MAIN,
    "article": RegionRole.ARTICLE,
    "complementary": RegionRole.COMPLEMENTARY,
    "contentinfo": RegionRole.CONTENTINFO,
    "search": RegionRole.SEARCH,
    "form": RegionRole.FORM,
    "dialog": RegionRole.DIALOG,
    "region": RegionRole.REGION,
}

#: Inline elements mapped to their Markdown emphasis hint.
_INLINE_HINTS: dict[str, str] = {
    "em": "emphasis",
    "i": "emphasis",
    "var": "emphasis",
    "cite": "emphasis",
    "dfn": "emphasis",
    "strong": "strong",
    "b": "strong",
    "mark": "mark",
    "del": "delete",
    "s": "delete",
    "strike": "delete",
    "ins": "insert",
    "u": "underline",
    "sub": "subscript",
    "sup": "superscript",
    "small": "small",
    "abbr": "abbr",
    "q": "quote",
    "time": "time",
    "kbd": "code",
    "samp": "code",
    "tt": "code",
    "span": "plain",
    "bdi": "plain",
    "bdo": "plain",
    "data": "plain",
    "ruby": "plain",
    "rt": "plain",
    "rp": "plain",
    "big": "plain",
    "font": "plain",
    "label": "plain",
    "legend": "plain",
    "output": "plain",
}

_MEDIA_TAGS: dict[str, MediaKind] = {
    "img": MediaKind.IMAGE,
    "picture": MediaKind.IMAGE,
    "audio": MediaKind.AUDIO,
    "video": MediaKind.VIDEO,
    "iframe": MediaKind.EMBED,
    "embed": MediaKind.EMBED,
    "object": MediaKind.OBJECT,
    "canvas": MediaKind.CANVAS,
    "svg": MediaKind.VECTOR,
}

_FORM_CONTROLS = frozenset(
    {"input", "button", "select", "option", "optgroup", "textarea", "fieldset", "meter", "progress"}
)

_GENERIC_CONTAINERS = frozenset(
    {"div", "p", "span", "body", "html", "section", "main", "center", "hgroup", "picture", "noscript"}
)

#: Elements excluded from the content surface by an explicit, counted rule.
#: They carry behaviour or presentation, not page content.  ``<script>`` holding
#: JSON-LD is intercepted before this set applies.
_NON_CONTENT_TAGS = frozenset({"script", "style", "head", "meta", "link", "base", "title"})

#: Elements preserved verbatim because no lossless Markdown form exists.
_RAW_SUBSUMED_TAGS = frozenset({"svg", "canvas", "math", "template", "object"})

#: Attributes retained on structural elements.  Anything not listed is dropped
#: from *structural* nodes only; unknown elements, media and form controls keep
#: their full attribute set so custom data cannot vanish.
_STRUCTURAL_ATTRIBUTES = frozenset(
    {
        "id", "role", "lang", "dir", "title", "href", "src", "alt", "colspan", "rowspan",
        "start", "value", "type", "headers", "scope", "datetime", "cite", "download",
        "hreflang", "target", "rel", "srcset", "sizes", "loading", "controls", "autoplay",
        "loop", "muted", "preload", "poster", "kind", "srclang", "label", "open",
        "reversed", "checked", "disabled", "name", "content", "property", "itemprop",
        "itemtype", "itemscope", "width", "height", "media", "sandbox", "allow", "usemap",
        "coords", "shape", "span", "abbr", "axis", "summary", "align", "valign",
    }
)

_URL_ATTRIBUTES = frozenset({"href", "src", "poster", "cite", "data", "action", "formaction"})

_TABLE_SECTIONS = frozenset({"thead", "tbody", "tfoot", "colgroup"})


@dataclass(slots=True)
class _Frame:
    """One open element on the traversal stack."""

    ir: IRNode
    pushed_role: bool
    verbatim: bool
    child_digests: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ExtractionResult:
    """Everything a single page traversal produces."""

    root: IRNode
    document_metadata: DocumentMetadata
    links: list[LinkRecord]
    media: list[MediaRecord]
    structured_data: list[dict[str, Any]]
    diagnostics: Diagnostics
    structure_hash: str
    content_hash: str
    template_fingerprints: dict[str, str]


class Extractor:
    """Converts one parsed DOM into a fully accounted PageIR node tree.

    An instance is single-use and not thread-safe; construct one per page.  This
    is deliberate: per-page instances keep all mutable traversal state local, so
    the extractor parallelises across pages with no shared memory.
    """

    def __init__(self, config: BuilderConfig, *, page_id: str, base_uri: str) -> None:
        self._config = config
        self._extract = config.extract
        self._normalize = config.normalize
        self._page_id = page_id
        self._base_uri = base_uri
        self._order = 0
        self._media_seq = 0
        self._links: list[LinkRecord] = []
        self._media: list[MediaRecord] = []
        self._structured: list[dict[str, Any]] = []
        self._diagnostics = Diagnostics()
        self._fingerprints: dict[str, str] = {}
        self._content_tokens: list[str] = []
        self._reject_tags = {tag.lower() for tag in self._extract.reject_tags}
        self._text_rules = tuple((rule, rule.compiled()) for rule in self._normalize.text_rules)

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def run(self, document: DomNode) -> ExtractionResult:
        """Extract ``document`` and return the complete result bundle."""
        metadata = self._extract_metadata(document)
        body = self._select_body(document)
        root_ir = self._new_node(
            kind=NodeKind.DOCUMENT,
            tag_name="#document",
            xpath="",
            state=PreservationState.NORMALIZED,
        )
        structure_digest = self._traverse(body, root_ir)
        content_hash = stable_digest(self._content_tokens)
        return ExtractionResult(
            root=root_ir,
            document_metadata=metadata,
            links=self._links,
            media=self._media,
            structured_data=self._structured,
            diagnostics=self._diagnostics,
            structure_hash=structure_digest,
            content_hash=content_hash,
            template_fingerprints=self._fingerprints,
        )

    # ------------------------------------------------------------------ #
    # Traversal
    # ------------------------------------------------------------------ #

    def _traverse(self, body: DomNode, root_ir: IRNode) -> str:
        """Run the ENTER/EXIT walk, returning the document structure digest.

        The walk maintains three parallel stacks folded into :class:`_Frame`:
        the open IR nodes, the region-role scope and the Merkle child digests.
        """
        root_frame = _Frame(ir=root_ir, pushed_role=False, verbatim=False)
        frames: list[_Frame] = [root_frame]
        roles: list[RegionRole] = [RegionRole.UNSPECIFIED]
        stack: list[tuple[DomNode, bool]] = [(child, False) for child in reversed(body.children)]
        verbatim_depth = 0
        node_budget = self._extract.max_dom_nodes

        while stack:
            dom_node, is_exit = stack.pop()

            if is_exit:
                frame = frames.pop()
                digest = self._fold(frame)
                frames[-1].child_digests.append(digest)
                if frame.pushed_role:
                    roles.pop()
                if frame.verbatim:
                    verbatim_depth -= 1
                continue

            self._order += 1
            if self._order > node_budget:
                self._diagnostics.warnings.append(
                    f"node budget {node_budget} exhausted; traversal truncated"
                )
                break

            if dom_node.type is NodeType.TEXT:
                self._emit_text(dom_node, frames[-1], roles[-1], verbatim=verbatim_depth > 0)
                continue
            if dom_node.type is NodeType.COMMENT:
                self._emit_comment(dom_node, frames[-1])
                continue

            outcome = self._enter_element(dom_node, frames[-1], roles[-1])
            if outcome is None:
                continue
            node, descend, pushed_role, verbatim = outcome
            if not descend:
                frames[-1].child_digests.append(self._leaf_digest(node))
                continue
            if pushed_role:
                roles.append(node.semantic_role)
            if verbatim:
                verbatim_depth += 1
            frames.append(_Frame(ir=node, pushed_role=pushed_role, verbatim=verbatim))
            stack.append((dom_node, True))
            stack.extend((child, False) for child in reversed(dom_node.children))

        while len(frames) > 1:  # tolerate the truncation break above
            frame = frames.pop()
            frames[-1].child_digests.append(self._fold(frame))
        return self._fold(root_frame)

    def _fold(self, frame: _Frame) -> str:
        """Close a frame: finalise fingerprints and return its Merkle digest."""
        node = frame.ir
        digest = token_digest(
            [node.kind.value, node.tag_name, node.semantic_role.value, *frame.child_digests]
        )
        if node.kind is NodeKind.REGION:
            fingerprint = digest[:16]
            node.attributes["template_fingerprint"] = fingerprint
            self._fingerprints[node.node_id] = fingerprint
        return digest

    def _leaf_digest(self, node: IRNode) -> str:
        """Return the Merkle digest of a childless node."""
        return token_digest([node.kind.value, node.tag_name, node.semantic_role.value])

    # ------------------------------------------------------------------ #
    # Node emission
    # ------------------------------------------------------------------ #

    def _emit_text(self, dom_node: DomNode, frame: _Frame, role: RegionRole, *, verbatim: bool) -> None:
        """Emit a text node, counting it only when it carries content."""
        raw = dom_node.text
        if verbatim:
            text = raw
        else:
            text = self._normalize_text(raw)
            if not text.strip():
                # Inter-element whitespace: retained for inline spacing but not
                # content-bearing, hence excluded from parity accounting.
                if text:
                    node = self._new_node(
                        kind=NodeKind.TEXT,
                        tag_name="#text",
                        xpath=dom_node.xpath,
                        state=PreservationState.NORMALIZED,
                        text=" ",
                        role=role,
                        markdown_hint="whitespace",
                    )
                    frame.ir.children.append(node)
                    frame.child_digests.append(self._leaf_digest(node))
                return
        node = self._new_node(
            kind=NodeKind.TEXT,
            tag_name="#text",
            xpath=dom_node.xpath,
            state=PreservationState.NORMALIZED,
            text=text,
            role=role,
            markdown_hint="verbatim" if verbatim else "",
        )
        frame.ir.children.append(node)
        frame.child_digests.append(self._leaf_digest(node))
        self._count_content(PreservationState.NORMALIZED)
        self._content_tokens.append(text.strip() if not verbatim else text)

    def _emit_comment(self, dom_node: DomNode, frame: _Frame) -> None:
        """Retain an HTML comment without counting it as page content."""
        node = self._new_node(
            kind=NodeKind.COMMENT,
            tag_name="#comment",
            xpath=dom_node.xpath,
            state=PreservationState.NORMALIZED,
            text=dom_node.text,
        )
        frame.ir.children.append(node)
        frame.child_digests.append(self._leaf_digest(node))
        self._bump("comments")

    def _enter_element(
        self, dom_node: DomNode, frame: _Frame, role: RegionRole
    ) -> tuple[IRNode, bool, bool, bool] | None:
        """Classify and emit one element.

        Returns
        -------
        ``None``
            The element was excluded by an explicit counted rule and its subtree
            is not traversed.
        ``(node, descend, pushed_role, verbatim)``
            The emitted IR node plus traversal directives.
        """
        tag = dom_node.tag

        if tag in self._reject_tags:
            node = self._new_node(
                kind=NodeKind.CONTAINER,
                tag_name=tag,
                xpath=dom_node.xpath,
                state=PreservationState.REJECTED_WITH_REASON,
                role=role,
                rejection_reason="configured reject_tags rule",
            )
            frame.ir.children.append(node)
            frame.child_digests.append(self._leaf_digest(node))
            self._count_content(PreservationState.REJECTED_WITH_REASON)
            self._diagnostics.record_rejection(
                node.node_id, dom_node.xpath, tag, "configured reject_tags rule"
            )
            return None

        if tag == "script":
            self._handle_script(dom_node, frame, role)
            return None

        if tag in _NON_CONTENT_TAGS:
            self._bump("non_content_elements")
            self._bump("skipped_subtree_nodes", _count_descendants(dom_node))
            return None

        if tag in _RAW_SUBSUMED_TAGS:
            return self._emit_raw(dom_node, frame, role)

        kind, hint, media_kind = self._classify(tag, dom_node.attrs)
        state = PreservationState.MEDIA_REFERENCED if media_kind else PreservationState.NORMALIZED
        if kind is NodeKind.UNKNOWN_ELEMENT:
            state = PreservationState.RAW_PRESERVED

        semantic_role, pushed_role = self._region_for(tag, dom_node.attrs, role)
        node = self._new_node(
            kind=kind,
            tag_name=tag,
            xpath=dom_node.xpath,
            state=state,
            role=semantic_role,
            markdown_hint=hint,
            attributes=self._filter_attributes(tag, dom_node.attrs, kind),
        )
        if kind is NodeKind.CODE_BLOCK and not hint:
            # The language class conventionally lives on the inner <code>, not
            # on the <pre>; a single-level look-ahead recovers it without a
            # second traversal.
            for child in dom_node.children:
                if child.is_element and child.tag == "code":
                    node.markdown_hint = _language_hint(child.attrs)
                    break
        if kind is NodeKind.HEADING:
            node.attributes["level"] = str(_HEADINGS[tag])
            self._bump(f"heading_h{_HEADINGS[tag]}")
            self._bump("headings")
        elif kind is NodeKind.LIST:
            node.attributes["ordered"] = "true" if tag == "ol" else "false"
            self._bump("lists")
        elif kind is NodeKind.LIST_ITEM:
            self._bump("list_items")
        elif kind is NodeKind.TABLE:
            self._bump("tables")
        elif kind is NodeKind.TABLE_ROW:
            self._bump("table_rows")
        elif kind is NodeKind.TABLE_CELL:
            self._bump("table_cells")
        elif kind is NodeKind.CODE_BLOCK:
            self._bump("code_blocks")
        elif kind is NodeKind.PARAGRAPH:
            self._bump("paragraphs")
        elif kind is NodeKind.UNKNOWN_ELEMENT:
            self._bump("unknown_elements")

        if media_kind is not None:
            record = self._build_media_record(dom_node, media_kind)
            node.media_id = record.media_id
            self._media.append(record)
            self._bump(f"media_{media_kind.value}")
            self._content_tokens.append(f"media:{record.resolved_src or record.src}")
        if kind is NodeKind.LINK:
            self._record_link(dom_node, semantic_role)

        frame.ir.children.append(node)
        self._count_content(state)

        descend = tag not in {"img", "br", "hr", "wbr", "input", "source", "track", "col", "area"}
        verbatim = tag == "pre"
        return node, descend, pushed_role, verbatim

    def _emit_raw(
        self, dom_node: DomNode, frame: _Frame, role: RegionRole
    ) -> tuple[IRNode, bool, bool, bool] | None:
        """Preserve a subtree verbatim as an escaped raw fragment.

        Applies to SVG, canvas, MathML, ``<template>`` and ``<object>``: content
        Markdown cannot express.  A LaTeX annotation inside MathML is lifted out
        first, because a source equation must never be re-derived (plan section 9.6).
        """
        tag = dom_node.tag
        latex = _mathml_latex(dom_node) if tag == "math" else ""
        kind = NodeKind.MATH if tag == "math" else NodeKind.RAW
        node = self._new_node(
            kind=kind,
            tag_name=tag,
            xpath=dom_node.xpath,
            state=PreservationState.RAW_PRESERVED,
            role=role,
            markdown_hint="latex" if latex else ("mathml" if tag == "math" else "raw_html"),
            attributes=dict(sorted(dom_node.attrs.items())),
            text=latex or to_html(dom_node, max_chars=self._extract.max_raw_fragment_chars),
        )
        if not self._extract.preserve_raw_fallback:
            node.preservation_state = PreservationState.REJECTED_WITH_REASON
            node.rejection_reason = "raw fallback disabled by configuration"
            node.text = ""
            self._diagnostics.record_rejection(node.node_id, dom_node.xpath, tag, node.rejection_reason)
        frame.ir.children.append(node)
        frame.child_digests.append(self._leaf_digest(node))
        self._count_content(node.preservation_state)
        subsumed = _count_descendants(dom_node)
        self._bump("raw_subsumed_nodes", subsumed)
        self._bump("math" if tag == "math" else "raw_fragments")
        if tag in {"canvas", "svg", "object"}:
            self._media.append(self._build_media_record(dom_node, _MEDIA_TAGS[tag]))
            node.media_id = self._media[-1].media_id
        self._content_tokens.append(f"raw:{tag}:{stable_digest(node.text, length=16)}")
        return None

    def _handle_script(self, dom_node: DomNode, frame: _Frame, role: RegionRole) -> None:
        """Capture JSON-LD and TeX payloads; count and skip everything else."""
        script_type = dom_node.attrs.get("type", "").lower()
        payload = dom_node.text_content()
        if self._extract.structured_data and script_type == "application/ld+json" and payload.strip():
            node = self._new_node(
                kind=NodeKind.STRUCTURED_DATA,
                tag_name="script",
                xpath=dom_node.xpath,
                state=PreservationState.NORMALIZED,
                role=role,
                markdown_hint="json_ld",
                text=payload.strip(),
            )
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError as exc:
                self._diagnostics.warnings.append(f"invalid JSON-LD at {dom_node.xpath}: {exc.msg}")
            else:
                self._structured.append({"format": "json-ld", "source": "body", "value": parsed})
                node.text = json.dumps(parsed, ensure_ascii=False, sort_keys=True, indent=2)
            frame.ir.children.append(node)
            frame.child_digests.append(self._leaf_digest(node))
            self._count_content(PreservationState.NORMALIZED)
            self._bump("structured_data_blocks")
            return
        if script_type in {"math/tex", "math/tex; mode=display", "application/x-tex"}:
            node = self._new_node(
                kind=NodeKind.MATH,
                tag_name="script",
                xpath=dom_node.xpath,
                state=PreservationState.NORMALIZED,
                role=role,
                markdown_hint="latex",
                text=payload.strip(),
                attributes={"display": "block"} if "display" in script_type else {},
            )
            frame.ir.children.append(node)
            frame.child_digests.append(self._leaf_digest(node))
            self._count_content(PreservationState.NORMALIZED)
            self._bump("math")
            return
        self._bump("non_content_elements")
        self._bump("skipped_subtree_nodes", _count_descendants(dom_node))

    # ------------------------------------------------------------------ #
    # Classification
    # ------------------------------------------------------------------ #

    def _classify(self, tag: str, attrs: dict[str, str]) -> tuple[NodeKind, str, MediaKind | None]:
        """Map a tag to ``(kind, markdown_hint, media_kind)``.

        Dispatch order matters: specific semantics first, structural families
        next, and finally the generic fallback that guarantees no unknown tag
        can be dropped.
        """
        if tag in _HEADINGS:
            return NodeKind.HEADING, "", None
        if tag == "p":
            return NodeKind.PARAGRAPH, "", None
        if tag == "a":
            return NodeKind.LINK, "", None
        if tag == "br":
            return NodeKind.LINE_BREAK, "", None
        if tag == "hr":
            return NodeKind.THEMATIC_BREAK, "", None
        if tag in {"ul", "ol", "menu"}:
            return NodeKind.LIST, "", None
        if tag == "li":
            return NodeKind.LIST_ITEM, "", None
        if tag == "dl":
            return NodeKind.DEFINITION_LIST, "", None
        if tag == "dt":
            return NodeKind.DEFINITION_TERM, "", None
        if tag == "dd":
            return NodeKind.DEFINITION_DETAIL, "", None
        if tag == "blockquote":
            return NodeKind.BLOCKQUOTE, "", None
        if tag == "pre":
            return NodeKind.CODE_BLOCK, _language_hint(attrs), None
        if tag == "code":
            return NodeKind.CODE_INLINE, _language_hint(attrs), None
        if tag == "table":
            return NodeKind.TABLE, "", None
        if tag in _TABLE_SECTIONS:
            return NodeKind.TABLE_SECTION, "", None
        if tag == "tr":
            return NodeKind.TABLE_ROW, "", None
        if tag in {"td", "th"}:
            return NodeKind.TABLE_CELL, "header" if tag == "th" else "", None
        if tag == "caption":
            return NodeKind.TABLE_CAPTION, "", None
        if tag == "figure":
            return NodeKind.FIGURE, "", None
        if tag == "figcaption":
            return NodeKind.FIGURE_CAPTION, "", None
        if tag == "details":
            return NodeKind.DETAILS, "", None
        if tag == "summary":
            return NodeKind.SUMMARY, "", None
        if tag == "address":
            return NodeKind.CONTAINER, "address", None
        media_kind = _MEDIA_TAGS.get(tag)
        if media_kind is not None:
            kind = NodeKind.EMBED if media_kind in {MediaKind.EMBED, MediaKind.OBJECT} else NodeKind.MEDIA
            return kind, "", media_kind
        if tag in {"source", "track"}:
            return NodeKind.MEDIA, "descriptor", None
        if tag in _FORM_CONTROLS:
            return NodeKind.FORM_CONTROL, "", None
        if tag in _INLINE_HINTS:
            return NodeKind.INLINE, _INLINE_HINTS[tag], None
        if tag in _REGION_TAGS or attrs.get("role", "").lower() in _ARIA_ROLE_MAP:
            return NodeKind.REGION, "", None
        if tag in _GENERIC_CONTAINERS:
            return NodeKind.CONTAINER, "", None
        # Generic fallback: custom elements, future HTML, framework components.
        return NodeKind.UNKNOWN_ELEMENT, "generic_element", None

    def _region_for(
        self, tag: str, attrs: dict[str, str], inherited: RegionRole
    ) -> tuple[RegionRole, bool]:
        """Return ``(role, pushed)`` for a candidate landmark element.

        Boilerplate is preserved and *labelled* rather than deleted
        (plan section 12); downstream retrieval may weight regions differently
        without the extractor destroying anything.
        """
        aria = attrs.get("role", "").lower()
        if aria in _ARIA_ROLE_MAP:
            return _ARIA_ROLE_MAP[aria], True
        if tag in _REGION_TAGS:
            return _REGION_TAGS[tag], True
        return inherited, False

    def _filter_attributes(self, tag: str, attrs: dict[str, str], kind: NodeKind) -> dict[str, str]:
        """Retain meaningful attributes and resolve URL-valued ones.

        Structural elements keep a curated set (class soup from utility-CSS
        frameworks would otherwise dominate the output).  Unknown elements,
        media and form controls keep everything except event handlers, so custom
        data attributes survive verbatim.
        """
        keep_all = kind in {NodeKind.UNKNOWN_ELEMENT, NodeKind.MEDIA, NodeKind.EMBED, NodeKind.FORM_CONTROL}
        result: dict[str, str] = {}
        for name, value in attrs.items():
            if name.startswith("on"):
                continue
            if not (
                keep_all
                or name in _STRUCTURAL_ATTRIBUTES
                or name.startswith(("data-", "aria-", "itemprop"))
            ):
                continue
            result[name] = value
            if name in _URL_ATTRIBUTES and value:
                resolved = resolve_url(self._base_uri, value)
                if resolved and resolved != value:
                    result[f"resolved_{name}"] = resolved
        if tag == "th" and "scope" not in result:
            result["scope"] = "col"
        return dict(sorted(result.items()))

    # ------------------------------------------------------------------ #
    # Side-table construction
    # ------------------------------------------------------------------ #

    def _record_link(self, dom_node: DomNode, role: RegionRole) -> None:
        """Append one outgoing-link edge (invariant INV-07)."""
        href = dom_node.attrs.get("href", "")
        resolved = resolve_url(self._base_uri, href)
        anchor = self._normalize_text(dom_node.text_content()).strip()
        if not anchor:
            anchor = dom_node.attrs.get("aria-label", "") or dom_node.attrs.get("title", "")
        self._links.append(
            LinkRecord(
                source_page_id=self._page_id,
                target_uri=href,
                resolved_uri=resolved,
                anchor_text=anchor,
                rel=dom_node.attrs.get("rel", ""),
                source_region=role,
                source_xpath=dom_node.xpath,
            )
        )
        self._bump("links")
        self._content_tokens.append(f"link:{resolved}|{anchor}")

    def _build_media_record(self, dom_node: DomNode, kind: MediaKind) -> MediaRecord:
        """Build the explicit media descriptor required by invariant INV-08."""
        self._media_seq += 1
        attrs = dom_node.attrs
        src = attrs.get("src", "") or attrs.get("data", "")
        record = MediaRecord(
            media_id=f"m{self._media_seq:04d}",
            kind=kind,
            tag_name=dom_node.tag,
            src=src,
            resolved_src=resolve_url(self._base_uri, src) if src else "",
            alt=attrs.get("alt", ""),
            title=attrs.get("title", ""),
            width=attrs.get("width", ""),
            height=attrs.get("height", ""),
            mime_type=attrs.get("type", ""),
            poster=resolve_url(self._base_uri, attrs.get("poster", "")) if attrs.get("poster") else "",
            accessible_label=attrs.get("aria-label", "") or attrs.get("aria-labelledby", ""),
            attributes={
                name: value for name, value in sorted(attrs.items()) if not name.startswith("on")
            },
            source_xpath=dom_node.xpath,
        )
        for child in dom_node.children:
            if not child.is_element:
                continue
            if child.tag == "source":
                record.sources.append(
                    {
                        "src": child.attrs.get("src", "") or child.attrs.get("srcset", ""),
                        "resolved_src": resolve_url(
                            self._base_uri, child.attrs.get("src", "") or child.attrs.get("srcset", "")
                        ),
                        "type": child.attrs.get("type", ""),
                        "media": child.attrs.get("media", ""),
                        "sizes": child.attrs.get("sizes", ""),
                    }
                )
            elif child.tag == "track":
                record.tracks.append(
                    {
                        "src": child.attrs.get("src", ""),
                        "resolved_src": resolve_url(self._base_uri, child.attrs.get("src", "")),
                        "kind": child.attrs.get("kind", ""),
                        "srclang": child.attrs.get("srclang", ""),
                        "label": child.attrs.get("label", ""),
                    }
                )
            elif child.tag == "img" and dom_node.tag == "picture":
                record.src = record.src or child.attrs.get("src", "")
                record.resolved_src = record.resolved_src or resolve_url(
                    self._base_uri, child.attrs.get("src", "")
                )
                record.alt = record.alt or child.attrs.get("alt", "")
        for candidate in _parse_srcset(attrs.get("srcset", "")):
            record.sources.append(
                {"src": candidate[0], "resolved_src": resolve_url(self._base_uri, candidate[0]),
                 "descriptor": candidate[1], "type": "", "media": ""}
            )
        return record

    def _extract_metadata(self, document: DomNode) -> DocumentMetadata:
        """Read head-level metadata.

        This is a bounded scan of ``<head>`` only -- typically a few dozen nodes
        -- so it does not affect the ``O(N)`` traversal cost, and keeping it
        separate leaves the body walk free of head-specific branching.
        """
        metadata = DocumentMetadata()
        html_elements = document.find_all("html")
        if html_elements:
            metadata.lang = html_elements[0].attrs.get("lang", "")
        titles = document.find_all("title")
        if titles:
            metadata.title = self._normalize_text(titles[0].text_content()).strip()
        for meta in document.find_all("meta"):
            name = (meta.attrs.get("name") or meta.attrs.get("property") or "").lower()
            content = meta.attrs.get("content", "")
            if not name or not content:
                if meta.attrs.get("charset"):
                    metadata.meta["charset"] = meta.attrs["charset"]
                continue
            if name.startswith("og:"):
                metadata.opengraph[name] = content
            metadata.meta[name] = content
            if name == "description":
                metadata.description = content
            elif name == "robots":
                metadata.robots = content
        for link in document.find_all("link"):
            rel = link.attrs.get("rel", "").lower()
            href = link.attrs.get("href", "")
            if not href:
                continue
            if "canonical" in rel:
                metadata.canonical_link = resolve_url(self._base_uri, href)
            elif "alternate" in rel and "markdown" in link.attrs.get("type", "").lower():
                metadata.alternate_markdown = resolve_url(self._base_uri, href)
            elif "describedby" in rel:
                metadata.described_by = resolve_url(self._base_uri, href)
        bases = document.find_all("base")
        if bases:
            metadata.base_href = bases[0].attrs.get("href", "")
        self._collect_head_structured_data(document)
        return metadata

    def _collect_head_structured_data(self, document: DomNode) -> None:
        """Capture JSON-LD declared in ``<head>``.

        Most sites put their schema.org payload in the head, which the body walk
        never reaches.  These blocks are recorded in ``structured_data`` and
        rendered in the page-metadata block; they are deliberately *not* added to
        the body inventory, because they are not body content and would then
        show up as a parity deficit against the serialized document.
        """
        heads = document.find_all("head")
        if not heads or not self._extract.structured_data:
            return
        for script in heads[0].find_all("script"):
            if script.attrs.get("type", "").lower() != "application/ld+json":
                continue
            payload = script.text_content().strip()
            if not payload:
                continue
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError as exc:
                self._diagnostics.warnings.append(
                    f"invalid JSON-LD at {script.xpath}: {exc.msg}"
                )
                continue
            self._structured.append({"format": "json-ld", "source": "head", "value": parsed})
            self._content_tokens.append(f"jsonld:{stable_digest(canonical_json(parsed), length=16)}")

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _select_body(self, document: DomNode) -> DomNode:
        """Return the ``<body>`` element, or the document itself when absent."""
        bodies = document.find_all("body")
        return bodies[0] if bodies else document

    def _new_node(
        self,
        *,
        kind: NodeKind,
        tag_name: str,
        xpath: str,
        state: PreservationState,
        text: str = "",
        role: RegionRole = RegionRole.UNSPECIFIED,
        markdown_hint: str = "",
        attributes: dict[str, str] | None = None,
        rejection_reason: str = "",
    ) -> IRNode:
        """Construct an IR node with a deterministic identity."""
        return IRNode(
            node_id=f"n{self._order:06d}",
            kind=kind,
            tag_name=tag_name,
            source_order=self._order,
            source_xpath=xpath,
            preservation_state=state,
            attributes=attributes or {},
            text=text,
            semantic_role=role,
            markdown_hint=markdown_hint,
            rejection_reason=rejection_reason,
        )

    def _normalize_text(self, text: str) -> str:
        """Apply Unicode normalisation, whitespace policy and configured rules.

        Rules operate on text payloads only and are applied in declaration
        order; none of them may delete structure (plan section 13).
        """
        if not text:
            return ""
        result = unicodedata.normalize(self._normalize.unicode_form, text)
        if self._normalize.collapse_whitespace:
            collapsed = " ".join(result.split())
            if result.strip() == "" and result:
                collapsed = " "
            elif result[:1].isspace():
                collapsed = f" {collapsed}"
            if result[-1:].isspace() and collapsed.strip():
                collapsed = f"{collapsed} "
            result = collapsed
        for rule, pattern in self._text_rules:
            result = pattern.sub(rule.replacement, result)
        return result

    def _count_content(self, state: PreservationState) -> None:
        """Record one captured content-bearing node under its terminal state."""
        diagnostics = self._diagnostics
        diagnostics.captured_content_nodes += 1
        if state is PreservationState.NORMALIZED:
            diagnostics.normalized_nodes += 1
        elif state is PreservationState.MEDIA_REFERENCED:
            diagnostics.media_referenced_nodes += 1
        elif state is PreservationState.RAW_PRESERVED:
            diagnostics.raw_preserved_nodes += 1
        else:
            diagnostics.rejected_nodes += 1

    def _bump(self, key: str, amount: int = 1) -> None:
        """Increment one inventory counter."""
        if amount:
            self._diagnostics.inventory[key] = self._diagnostics.inventory.get(key, 0) + amount


# --------------------------------------------------------------------------- #
# Module-level helpers
# --------------------------------------------------------------------------- #


def _count_descendants(node: DomNode) -> int:
    """Return the number of nodes in ``node``'s subtree, excluding ``node``."""
    total = 0
    stack = list(node.children)
    while stack:
        current = stack.pop()
        total += 1
        stack.extend(current.children)
    return total


def _language_hint(attrs: dict[str, str]) -> str:
    """Derive a code language from conventional class/data attributes."""
    for key in ("data-lang", "data-language", "lang"):
        value = attrs.get(key, "").strip()
        if value:
            return value.lower()
    for token in attrs.get("class", "").split():
        lowered = token.lower()
        for prefix in ("language-", "lang-", "highlight-", "brush:"):
            if lowered.startswith(prefix):
                return lowered[len(prefix) :].strip(": ")
    return ""


def _mathml_latex(node: DomNode) -> str:
    """Return the LaTeX annotation embedded in a MathML subtree, if any.

    Preservation order is LaTeX > MathML > accessible text > raw fragment
    (plan section 9.6); an equation already expressed as source is never
    re-derived.
    """
    for annotation in node.find_all("annotation"):
        encoding = annotation.attrs.get("encoding", "").lower()
        if "tex" in encoding:
            return annotation.text_content().strip()
    return node.attrs.get("alttext", "").strip()


def _parse_srcset(value: str) -> list[tuple[str, str]]:
    """Parse an HTML ``srcset`` attribute into ``(url, descriptor)`` pairs."""
    candidates: list[tuple[str, str]] = []
    for chunk in value.split(","):
        parts = chunk.strip().split()
        if not parts:
            continue
        candidates.append((parts[0], parts[1] if len(parts) > 1 else ""))
    return candidates
