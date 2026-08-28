"""HTML decoding and tolerant DOM construction with two parser profiles.

Module role
-----------
Implements plan section 7.  Real-world HTML is malformed far more often than it
is well formed, so the parser must *recover* rather than reject.  Two profiles
are offered and the one actually used is recorded in
:class:`~llmstxt_builder.model.Provenance`:

``stdlib`` (default, reference profile)
    Compatibility path built on :class:`html.parser.HTMLParser` with explicit
    implied-end-tag rules.  Needs no compiled dependency and -- decisively --
    understands the full HTML5 void-element set.
``lxml`` (opt-in fast path)
    libxml2's recovering HTML parser: several times faster, and the profile to
    choose when parse CPU actually dominates.  Known limitation: libxml2's
    element table predates HTML5, so it silently drops some HTML5-only void
    elements (``<track>`` among them).  That would violate invariant INV-08, so
    it is **not** selected automatically; ``auto`` resolves to ``stdlib``.
    Parse cost is rarely the bottleneck anyway -- at 90K pages the dominant term
    is network and render latency (plan section 29).

Both profiles emit the same :class:`DomNode` structure, so nothing downstream of
this module can observe which one ran.  Parser output is *not* trusted as final
semantics; it feeds the deterministic walk in :mod:`llmstxt_builder.extract`.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser
from typing import Any

from .errors import ParseError

__all__ = ["NodeType", "DomNode", "decode_html", "parse_document", "to_html", "available_profiles"]

#: Elements that never have children or an end tag.
VOID_ELEMENTS: frozenset[str] = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }
)

#: Elements whose content is raw text rather than markup.
RAW_TEXT_ELEMENTS: frozenset[str] = frozenset({"script", "style", "title", "textarea"})

#: Block-level elements that implicitly close an open ``<p>``.
_CLOSES_PARAGRAPH: frozenset[str] = frozenset(
    {
        "address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset",
        "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
        "header", "hgroup", "hr", "main", "menu", "nav", "ol", "p", "pre", "section",
        "table", "ul",
    }
)

#: Start tags that implicitly close the listed currently-open elements.
_IMPLIED_END_TAGS: dict[str, frozenset[str]] = {
    "li": frozenset({"li"}),
    "dt": frozenset({"dt", "dd"}),
    "dd": frozenset({"dt", "dd"}),
    "option": frozenset({"option"}),
    "optgroup": frozenset({"option", "optgroup"}),
    "tr": frozenset({"td", "th", "tr"}),
    "td": frozenset({"td", "th"}),
    "th": frozenset({"td", "th"}),
    "thead": frozenset({"td", "th", "tr", "tbody", "thead", "tfoot"}),
    "tbody": frozenset({"td", "th", "tr", "tbody", "thead", "tfoot"}),
    "tfoot": frozenset({"td", "th", "tr", "tbody", "thead", "tfoot"}),
}

_META_CHARSET = re.compile(
    rb"""<meta[^>]+?charset\s*=\s*["']?\s*([a-zA-Z0-9_\-:.]+)""", re.IGNORECASE
)
_XML_DECLARATION = re.compile(rb"""<\?xml[^>]+encoding\s*=\s*["']([a-zA-Z0-9_\-:.]+)["']""")

#: HTML parsers lower-case every attribute name, but SVG and MathML are
#: case-sensitive.  Raw-fragment serialization restores the canonical spelling
#: so a preserved ``<svg>`` still renders.
_CASE_SENSITIVE_ATTRIBUTES: dict[str, str] = {
    "attributename": "attributeName", "attributetype": "attributeType",
    "basefrequency": "baseFrequency", "calcmode": "calcMode",
    "clippathunits": "clipPathUnits", "diffuseconstant": "diffuseConstant",
    "edgemode": "edgeMode", "filterunits": "filterUnits",
    "gradienttransform": "gradientTransform", "gradientunits": "gradientUnits",
    "kernelmatrix": "kernelMatrix", "keypoints": "keyPoints",
    "keysplines": "keySplines", "keytimes": "keyTimes", "lengthadjust": "lengthAdjust",
    "markerheight": "markerHeight", "markerunits": "markerUnits",
    "markerwidth": "markerWidth", "maskcontentunits": "maskContentUnits",
    "maskunits": "maskUnits", "numoctaves": "numOctaves",
    "patterncontentunits": "patternContentUnits", "patterntransform": "patternTransform",
    "patternunits": "patternUnits", "pointsatx": "pointsAtX", "pointsaty": "pointsAtY",
    "pointsatz": "pointsAtZ", "preservealpha": "preserveAlpha",
    "preserveaspectratio": "preserveAspectRatio", "primitiveunits": "primitiveUnits",
    "refx": "refX", "refy": "refY", "repeatcount": "repeatCount", "repeatdur": "repeatDur",
    "requiredextensions": "requiredExtensions", "requiredfeatures": "requiredFeatures",
    "specularconstant": "specularConstant", "specularexponent": "specularExponent",
    "spreadmethod": "spreadMethod", "startoffset": "startOffset",
    "stddeviation": "stdDeviation", "stitchtiles": "stitchTiles",
    "surfacescale": "surfaceScale", "systemlanguage": "systemLanguage",
    "tablevalues": "tableValues", "targetx": "targetX", "targety": "targetY",
    "textlength": "textLength", "viewbox": "viewBox", "viewtarget": "viewTarget",
    "xchannelselector": "xChannelSelector", "ychannelselector": "yChannelSelector",
    "zoomandpan": "zoomAndPan",
}

#: Byte-order marks mapped to their encodings, checked before any heuristic.
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


class NodeType(enum.Enum):
    """Kind of a DOM node retained by the builders."""

    ELEMENT = "element"
    TEXT = "text"
    COMMENT = "comment"


@dataclass(slots=True)
class DomNode:
    """A single node of the intermediate DOM.

    The structure is intentionally minimal: no live parent pointers, no CSS
    engine, no mutation API.  It exists to be walked exactly once.
    """

    type: NodeType
    tag: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list[DomNode] = field(default_factory=list)
    xpath: str = ""

    @property
    def is_element(self) -> bool:
        """Return whether this node is an element."""
        return self.type is NodeType.ELEMENT

    def find_all(self, tag: str) -> list[DomNode]:
        """Return every descendant element with ``tag`` in document order."""
        found: list[DomNode] = []
        stack = [self]
        while stack:
            node = stack.pop()
            if node.is_element and node.tag == tag:
                found.append(node)
            stack.extend(reversed(node.children))
        return found

    def text_content(self) -> str:
        """Return concatenated descendant text in document order."""
        chunks: list[str] = []
        stack = [self]
        while stack:
            node = stack.pop()
            if node.type is NodeType.TEXT:
                chunks.append(node.text)
            stack.extend(reversed(node.children))
        return "".join(chunks)


# --------------------------------------------------------------------------- #
# Decoding
# --------------------------------------------------------------------------- #


def decode_html(data: bytes, *, declared_charset: str = "") -> tuple[str, str]:
    """Decode HTML bytes to text, returning ``(text, encoding_used)``.

    Precedence follows the HTML standard's sniffing order: BOM, then transport
    charset, then an in-document ``<meta charset>``/XML declaration, then UTF-8,
    then a Windows-1252 fallback that cannot fail.  Decoding never raises: a
    replacement-character decode is strictly better than losing the page, and
    the chosen encoding is recorded in fetch metadata.
    """
    if not data:
        return "", "utf-8"
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return data.decode(encoding, errors="replace"), encoding

    candidates: list[str] = []
    if declared_charset:
        candidates.append(declared_charset)
    head = data[:4096]
    for pattern in (_META_CHARSET, _XML_DECLARATION):
        match = pattern.search(head)
        if match:
            candidates.append(match.group(1).decode("ascii", errors="ignore"))
    candidates.extend(("utf-8", "cp1252"))

    for candidate in candidates:
        normalized = candidate.strip().strip("\"'").lower()
        if not normalized:
            continue
        try:
            return data.decode(normalized), normalized
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace"), "utf-8"


def available_profiles() -> tuple[str, ...]:
    """Return the parser profiles usable in this interpreter."""
    try:  # pragma: no cover - dependency-dependent
        import lxml.html  # noqa: F401
    except ImportError:  # pragma: no cover
        return ("stdlib",)
    return ("lxml", "stdlib")


def parse_document(markup: str, *, profile: str = "auto") -> tuple[DomNode, str]:
    """Parse ``markup`` into a document root, returning ``(root, profile_used)``.

    The returned root is a synthetic ``#document`` element; the real ``<html>``
    element (when present) is its child.  XPaths are pre-computed by the builder
    so the extraction walk stays a single pass.
    """
    requested = profile
    if profile == "auto":
        # Fidelity beats throughput: see the module docstring for why ``auto``
        # does not resolve to the faster libxml2 profile.
        requested = "stdlib"
    if requested == "lxml":
        try:
            return _parse_with_lxml(markup), "lxml"
        except ImportError:
            requested = "stdlib"
        except Exception as exc:  # pragma: no cover - libxml2 hard failure
            raise ParseError("lxml failed to build a document", reason=str(exc)) from exc
    if requested != "stdlib":
        raise ParseError("unknown parser profile", profile=profile)
    return _parse_with_stdlib(markup), "stdlib"


# --------------------------------------------------------------------------- #
# Compatibility profile
# --------------------------------------------------------------------------- #


class _StdlibTreeBuilder(HTMLParser):
    """Tolerant tree builder over :class:`html.parser.HTMLParser`.

    Recovery rules implemented:

    * void elements never open a scope;
    * a start tag listed in :data:`_IMPLIED_END_TAGS` closes its peers;
    * a block-level start tag closes an open ``<p>``;
    * an end tag with no matching open element is ignored rather than fatal;
    * an end tag that matches a deeper ancestor closes every element between.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = DomNode(NodeType.ELEMENT, tag="#document", xpath="")
        self._stack: list[DomNode] = [self.root]

    # -- helpers ----------------------------------------------------------- #

    def _current(self) -> DomNode:
        return self._stack[-1]

    def _append(self, node: DomNode) -> None:
        parent = self._current()
        node.xpath = _child_xpath(parent, node)
        parent.children.append(node)

    def _close_until(self, tags: frozenset[str]) -> None:
        while len(self._stack) > 1 and self._current().tag in tags:
            self._stack.pop()

    # -- HTMLParser interface ---------------------------------------------- #

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        implied = _IMPLIED_END_TAGS.get(tag)
        if implied:
            self._close_until(implied)
        if tag in _CLOSES_PARAGRAPH:
            self._close_until(frozenset({"p"}))
        node = DomNode(
            NodeType.ELEMENT,
            tag=tag,
            attrs={name.lower(): (value if value is not None else "") for name, value in attrs},
        )
        self._append(node)
        if tag not in VOID_ELEMENTS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_ELEMENTS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in VOID_ELEMENTS:
            return
        for depth in range(len(self._stack) - 1, 0, -1):
            if self._stack[depth].tag == tag:
                del self._stack[depth:]
                return
        # Unmatched end tag: ignored, matching browser recovery behaviour.

    def handle_data(self, data: str) -> None:
        if data:
            self._append(DomNode(NodeType.TEXT, text=data))

    def handle_comment(self, data: str) -> None:
        self._append(DomNode(NodeType.COMMENT, text=data))

    def handle_entityref(self, name: str) -> None:  # pragma: no cover - convert_charrefs=True
        self._append(DomNode(NodeType.TEXT, text=f"&{name};"))

    def handle_charref(self, name: str) -> None:  # pragma: no cover - convert_charrefs=True
        self._append(DomNode(NodeType.TEXT, text=f"&#{name};"))

    def error(self, message: str) -> None:  # pragma: no cover - legacy hook
        """Swallow parser errors; recovery is the whole point of this profile."""


def _parse_with_stdlib(markup: str) -> DomNode:
    """Build a document using the pure-Python compatibility profile."""
    builder = _StdlibTreeBuilder()
    try:
        builder.feed(markup)
        builder.close()
    except Exception as exc:  # pragma: no cover - HTMLParser is very tolerant
        raise ParseError("stdlib parser failed", reason=str(exc)) from exc
    return builder.root


# --------------------------------------------------------------------------- #
# Fast profile
# --------------------------------------------------------------------------- #


def _parse_with_lxml(markup: str) -> DomNode:
    """Build a document using libxml2's recovering HTML parser."""
    from lxml import etree  # type: ignore[import-not-found]
    from lxml import html as lxml_html

    parser = lxml_html.HTMLParser(recover=True, remove_comments=False, remove_pis=True)
    tree = lxml_html.document_fromstring(markup or "<html></html>", parser=parser)
    root = DomNode(NodeType.ELEMENT, tag="#document", xpath="")
    converted = _convert_lxml_element(tree, root, etree)
    root.children.append(converted)
    return root


def _convert_lxml_element(element: Any, parent: DomNode, etree: Any) -> DomNode:
    """Convert an lxml element subtree into :class:`DomNode` form, iteratively."""
    node = _lxml_node(element, etree)
    node.xpath = _child_xpath(parent, node)
    stack: list[tuple[Any, DomNode]] = [(element, node)]
    while stack:
        source, target = stack.pop()
        if source.text:
            child = DomNode(NodeType.TEXT, text=source.text)
            child.xpath = _child_xpath(target, child)
            target.children.append(child)
        for source_child in source:
            child_node = _lxml_node(source_child, etree)
            child_node.xpath = _child_xpath(target, child_node)
            target.children.append(child_node)
            if child_node.type is NodeType.ELEMENT:
                stack.append((source_child, child_node))
            if source_child.tail:
                tail = DomNode(NodeType.TEXT, text=source_child.tail)
                tail.xpath = _child_xpath(target, tail)
                target.children.append(tail)
    return node


def _lxml_node(element: Any, etree: Any) -> DomNode:
    """Map one lxml element (or comment) to a :class:`DomNode` shell."""
    tag = element.tag
    if not isinstance(tag, str):
        if tag is etree.Comment:
            return DomNode(NodeType.COMMENT, text=element.text or "")
        return DomNode(NodeType.COMMENT, text="")
    return DomNode(
        NodeType.ELEMENT,
        tag=tag.lower(),
        attrs={str(name).lower(): str(value) for name, value in element.attrib.items()},
    )


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #


def _child_xpath(parent: DomNode, child: DomNode) -> str:
    """Return the positional XPath of ``child`` about to be appended to ``parent``.

    Positions are 1-based and per node test, matching XPath semantics, so the
    emitted path can be pasted straight into browser dev-tools.
    """
    if child.type is NodeType.TEXT:
        step = f"text()[{1 + sum(1 for item in parent.children if item.type is NodeType.TEXT)}]"
    elif child.type is NodeType.COMMENT:
        step = f"comment()[{1 + sum(1 for item in parent.children if item.type is NodeType.COMMENT)}]"
    else:
        occurrence = 1 + sum(
            1 for item in parent.children if item.type is NodeType.ELEMENT and item.tag == child.tag
        )
        step = f"{child.tag}[{occurrence}]"
    base = parent.xpath
    return f"{base}/{step}" if base else f"/{step}"


def to_html(node: DomNode, *, max_chars: int = 0) -> str:
    """Re-serialise a DOM subtree back to HTML for raw preservation.

    Used by the ``RAW_PRESERVED`` path (plan section 11, step 7) when no lossless
    Markdown form exists.  Output is deterministic: attributes are emitted in
    sorted order and always double-quoted.
    """
    chunks: list[str] = []
    stack: list[tuple[DomNode, bool]] = [(node, False)]
    while stack:
        current, closing = stack.pop()
        if closing:
            chunks.append(f"</{current.tag}>")
            continue
        if current.type is NodeType.TEXT:
            chunks.append(escape(current.text, quote=False))
            continue
        if current.type is NodeType.COMMENT:
            chunks.append(f"<!--{current.text}-->")
            continue
        attributes = "".join(
            f' {_CASE_SENSITIVE_ATTRIBUTES.get(name, name)}="{escape(value, quote=True)}"'
            for name, value in sorted(current.attrs.items())
        )
        if current.tag in VOID_ELEMENTS:
            chunks.append(f"<{current.tag}{attributes} />")
            continue
        chunks.append(f"<{current.tag}{attributes}>")
        stack.append((current, True))
        stack.extend((child, False) for child in reversed(current.children))
    rendered = "".join(chunks)
    if max_chars and len(rendered) > max_chars:
        return f"{rendered[:max_chars]}\n<!-- truncated: {len(rendered) - max_chars} characters -->"
    return rendered
