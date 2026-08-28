"""Deterministic PageIR to Markdown serialization.

Module role
-----------
Implements plan sections 9, 10, 11 and 15.  The serializer is a pure function of
``(PageIR, configuration)``: no clocks, no randomness, no dictionary-order
dependence, so two runs over identical input produce byte-identical documents
(invariant INV-11).

Representation strategy
-----------------------
Markdown alone cannot express media attributes, custom elements or complex
tables.  Rather than degrade those to prose -- which would be silent loss -- the
serializer emits deterministic XML-style extension tags *inside* Markdown:

``<region>``        labelled boilerplate/semantic region (plan section 12)
``<media:image>``   full media attribute surface (plan section 10)
``<dom:element>``   generic custom/future element (plan section 11)
``<raw-html>``      escaped verbatim fragment, the last-resort preservation state

Human-friendly Markdown is emitted *alongside* the machine tag where both are
possible (for example an image emits ``![alt](src)`` and a ``<media:image>``
record), giving LLM readability without discarding attributes.

Profiles (``output.profile``)
-----------------------------
``agent`` (default)
    Model-input-first.  The guiding rule is the smallest set of high-signal
    tokens that still represents every captured node: build telemetry, the
    duplicated link map, OpenGraph restatements of the title, template
    fingerprints and verbatim raw payloads are replaced by nothing or by a short
    labelled reference.  Source metadata leads the document, matching the
    ``<source>``-then-content shape recommended for documents given to a model.
``fidelity``
    Archival.  Everything verbatim, including the raw fragments and the
    loss-accounting ledger.

Both profiles emit exactly one element per captured content node, so the parity
and accounting gates behave identically under either: the profile changes how
much is said about each node, never how many are represented.

Traversal
---------
Rendering is an iterative post-order fold over the IR: children are composed
into :class:`_Fragment` values, and each node combines its children's fragments.
Recursion is avoided for the same reason as in extraction -- document depth is
not under our control.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .config import BuilderConfig
from .errors import SerializationError
from .model import IRNode, MediaRecord, NodeKind, PageIR, PreservationState

__all__ = ["SerializedPage", "MarkdownSerializer", "render_page"]

#: Characters escaped everywhere in ordinary Markdown text.  ``<`` and ``>`` are
#: deliberately absent: escaping them unconditionally litters prose with
#: backslashes (``Research \> Publish``), and CommonMark only treats ``<`` as
#: special when it actually opens a tag or an autolink.  That case is handled
#: contextually in :func:`_escape_inline`.
_ESCAPES = str.maketrans(
    {
        "\\": "\\\\",
        "`": "\\`",
        "*": "\\*",
        "_": "\\_",
        "[": "\\[",
        "]": "\\]",
    }
)

#: ``<`` needs escaping only where it could begin a tag, closing tag or autolink.
_AMBIGUOUS_ANGLE = re.compile(r"<(?=[A-Za-z/!?])")

#: Largest structured-data payload carried inline by the agent profile.  Beyond
#: this a JSON-LD blob costs more context than the entities it contributes.
_AGENT_STRUCTURED_DATA_LIMIT = 2000

_INLINE_WRAPPERS: dict[str, tuple[str, str]] = {
    "emphasis": ("*", "*"),
    "strong": ("**", "**"),
    "delete": ("~~", "~~"),
    "mark": ("==", "=="),
    "code": ("`", "`"),
    "quote": ('"', '"'),
    "superscript": ("^", "^"),
    "subscript": ("~", "~"),
}


@dataclass(slots=True)
class SerializedPage:
    """Rendered Markdown plus the semantic inventory it actually contains."""

    markdown: str
    inventory: dict[str, int]
    byte_length: int


@dataclass(slots=True)
class _Fragment:
    """One rendered node: its text plus whatever structure its parent needs."""

    text: str
    is_block: bool
    data: dict[str, Any] = field(default_factory=dict)


class MarkdownSerializer:
    """Renders one :class:`~llmstxt_builder.model.PageIR` to Markdown."""

    def __init__(self, config: BuilderConfig) -> None:
        self._config = config
        self._output = config.output
        self._extract = config.extract
        self._agent_profile = config.output.profile == "agent"
        self._media: dict[str, MediaRecord] = {}
        self._inventory: dict[str, int] = {}

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def render(self, page: PageIR) -> SerializedPage:
        """Render ``page`` into a self-describing Markdown document."""
        self._media = {record.media_id: record for record in page.media}
        self._inventory = {}
        try:
            body = self._render_tree(page.root)
        except RecursionError as exc:  # pragma: no cover - defensive
            raise SerializationError("IR depth exceeded rendering limits", page_id=page.page_id) from exc

        sections: list[str] = []
        if self._output.include_front_matter:
            sections.append(self._front_matter(page))
        if not self._agent_profile:
            sections.append(f"# {_escape_inline(page.title)}")
        sections.append(self._page_metadata_block(page))
        if body.strip():
            sections.append(body.strip())
        # The agent profile omits both machine blocks below: the link map is
        # reproduced verbatim in link-map.json and the ledger in
        # build-report.json, so carrying them in every document spends context on
        # bytes the reader already has elsewhere.
        if self._output.include_link_section and page.outgoing_links and not self._agent_profile:
            sections.append(self._link_section(page))
        if self._output.include_diagnostics and not self._agent_profile:
            sections.append(self._diagnostics_section(page))
        markdown = "\n\n".join(part for part in sections if part).strip() + "\n"
        return SerializedPage(
            markdown=markdown,
            inventory=dict(sorted(self._inventory.items())),
            byte_length=len(markdown.encode("utf-8")),
        )

    # ------------------------------------------------------------------ #
    # Tree rendering
    # ------------------------------------------------------------------ #

    def _render_tree(self, root: IRNode) -> str:
        """Iterative post-order fold producing the document body."""
        stack: list[tuple[IRNode, bool]] = [(root, False)]
        values: list[list[_Fragment]] = [[]]
        while stack:
            node, is_exit = stack.pop()
            if is_exit:
                children = values.pop()
                values[-1].append(self._compose(node, children))
                continue
            if not node.children:
                values[-1].append(self._compose(node, []))
                continue
            values.append([])
            stack.append((node, True))
            stack.extend((child, False) for child in reversed(node.children))
        return values[0][0].text if values[0] else ""

    def _compose(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        """Combine a node with its rendered children (dispatch table)."""
        kind = node.kind
        if node.preservation_state is PreservationState.REJECTED_WITH_REASON:
            return _Fragment(
                f"<rejected-node tag=\"{_attr(node.tag_name)}\" reason=\"{_attr(node.rejection_reason)}\" "
                f"source_xpath=\"{_attr(node.source_xpath)}\" />",
                True,
            )

        handler = getattr(self, f"_compose_{kind.value}", None)
        if handler is not None:
            return handler(node, children)  # type: ignore[no-any-return]
        return self._compose_container(node, children)

    # -- leaves ------------------------------------------------------------ #

    def _compose_text(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        if node.markdown_hint == "verbatim":
            return _Fragment(node.text, False, {"verbatim": True})
        if node.markdown_hint == "whitespace":
            return _Fragment(" ", False)
        return _Fragment(_escape_inline(node.text), False)

    def _compose_line_break(self, _node: IRNode, _children: list[_Fragment]) -> _Fragment:
        return _Fragment("  \n", False)

    def _compose_thematic_break(self, _node: IRNode, _children: list[_Fragment]) -> _Fragment:
        return _Fragment("---", True)

    def _compose_comment(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        text = node.text.strip()
        return _Fragment(f"<!-- {text} -->" if text else "", True)

    # -- inline ------------------------------------------------------------ #

    def _compose_inline(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        inner = self._inline_join(children)
        prefix, suffix = _INLINE_WRAPPERS.get(node.markdown_hint, ("", ""))
        if not inner.strip():
            return _Fragment(inner, False)
        rendered = f"{prefix}{inner}{suffix}"
        if node.markdown_hint == "abbr" and node.attributes.get("title"):
            rendered = f"{rendered} ({_escape_inline(node.attributes['title'])})"
        return _Fragment(rendered, False)

    def _compose_code_inline(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = _ir_text(node) or self._inline_join(children)
        if not text:
            return _Fragment("", False)
        fence = "`" * (_longest_backtick_run(text) + 1)
        pad = " " if text.startswith("`") or text.endswith("`") else ""
        self._count("code_inline")
        return _Fragment(f"{fence}{pad}{text}{pad}{fence}", False)

    def _compose_link(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        target = node.attributes.get("resolved_href") or node.attributes.get("href", "")
        label = self._inline_join(children).strip() or _escape_inline(
            node.attributes.get("title", "") or target
        )
        self._count("links")
        if not target:
            return _Fragment(label, False)
        title = node.attributes.get("title", "")
        suffix = f' "{_attr(title)}"' if title else ""
        return _Fragment(f"[{label}]({_encode_target(target)}{suffix})", False)

    # -- blocks ------------------------------------------------------------ #

    def _compose_heading(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        level = int(node.attributes.get("level", "1") or 1)
        text = self._inline_join(children).strip()
        self._count("headings")
        self._count(f"heading_h{level}")
        if not text:
            return _Fragment("", True)
        return _Fragment(f"{'#' * level} {text}", True)

    def _compose_paragraph(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._block_join(children).strip()
        if text:
            self._count("paragraphs")
        return _Fragment(text, True)

    def _compose_blockquote(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        inner = self._block_join(children).strip()
        if not inner:
            return _Fragment("", True)
        quoted = "\n".join(f"> {line}" if line else ">" for line in inner.split("\n"))
        return _Fragment(quoted, True)

    def _compose_list(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        ordered = node.attributes.get("ordered") == "true"
        try:
            start = int(node.attributes.get("start", "1") or 1)
        except ValueError:
            start = 1
        self._count("lists")
        items = [fragment for fragment in children if fragment.data.get("list_item")]
        if not items:
            return _Fragment(self._block_join(children).strip(), True)
        lines: list[str] = []
        for index, fragment in enumerate(items):
            marker = f"{start + index}. " if ordered else "- "
            marker = f"{marker}{fragment.data.get('task', '')}"
            body = fragment.text.strip("\n")
            indent = " " * len(marker)
            rendered = "\n".join(
                (marker + line) if position == 0 else (indent + line) if line else ""
                for position, line in enumerate(body.split("\n"))
            )
            lines.append(rendered)
        return _Fragment("\n".join(lines), True)

    def _compose_list_item(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        """Render a list item, lifting a leading checkbox into GFM task syntax.

        The checkbox control is consumed rather than rendered twice: its state is
        fully expressed by ``[x]``/``[ ]``, so emitting the generic element form
        as well would duplicate the same fact.
        """
        self._count("list_items")
        task = ""
        for child in node.children:
            if child.kind is NodeKind.FORM_CONTROL and child.attributes.get("type") == "checkbox":
                task = "[x] " if "checked" in child.attributes else "[ ] "
                break
        retained = [fragment for fragment in children if not (task and fragment.data.get("checkbox"))]
        return _Fragment(self._block_join(retained).strip(), True, {"list_item": True, "task": task})

    def _compose_definition_list(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        self._count("definition_lists")
        return _Fragment(self._block_join(children).strip(), True)

    def _compose_definition_term(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._inline_join(children).strip()
        return _Fragment(f"**{text}**" if text else "", True)

    def _compose_definition_detail(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._block_join(children).strip()
        return _Fragment(f": {text}" if text else "", True)

    def _compose_code_block(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        code = _ir_text(node).strip("\n")
        language = node.markdown_hint if node.markdown_hint not in {"", "generic_element"} else ""
        fence = "`" * max(3, _longest_backtick_run(code) + 1)
        self._count("code_blocks")
        return _Fragment(f"{fence}{language}\n{code}\n{fence}", True)

    def _compose_math(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        """Render an equation, preferring source LaTeX over MathML.

        Inline equations stay inline: promoting every ``<math>`` to a display
        block would shred the surrounding sentence, which is a semantic loss even
        though no character disappears.
        """
        self._count("math")
        payload = node.text.strip()
        display = node.attributes.get("display", "") == "block"
        if node.markdown_hint == "latex" and payload:
            return _Fragment(f"$$\n{payload}\n$$" if display else f"${payload}$", display)
        return _Fragment(
            f'<math:mathml source_xpath="{_attr(node.source_xpath)}">\n{payload}\n</math:mathml>', True
        )

    def _compose_structured_data(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        self._count("structured_data_blocks")
        return _Fragment(f"```json\n{node.text.strip()}\n```", True)

    def _compose_figure(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        self._count("figures")
        return _Fragment(self._block_join(children).strip(), True)

    def _compose_figure_caption(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._block_join(children).strip()
        return _Fragment(f"*{text}*" if text else "", True)

    def _compose_details(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        return _Fragment(self._block_join(children).strip(), True)

    def _compose_summary(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._inline_join(children).strip()
        return _Fragment(f"**{text}**" if text else "", True)

    def _compose_region(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        inner = self._block_join(children).strip()
        if not self._extract.preserve_boilerplate and node.semantic_role.value in {
            "banner",
            "navigation",
            "contentinfo",
        }:
            return _Fragment("", True)
        self._count("regions")
        # The fingerprint is a deduplication key for the build, not information a
        # reader can use; it stays in the manifest and out of the agent document.
        fingerprint = "" if self._agent_profile else node.attributes.get("template_fingerprint", "")
        attributes = f'role="{_attr(node.semantic_role.value)}"'
        if fingerprint:
            attributes += f' template_fingerprint="{_attr(fingerprint)}"'
        if not inner:
            return _Fragment(f"<region {attributes} />", True)
        if self._agent_profile:
            nested = [item for item in children if item.data.get("region") and item.text.strip()]
            if len(nested) == 1 and nested[0].text.strip() == inner:
                # A landmark whose whole content is one inner landmark (a
                # <header> wrapping only a <nav>) states nothing the inner one
                # does not: two wrappers cost tokens and add a nesting level for
                # the reader to unpick.
                return nested[0]
        return _Fragment(f"<region {attributes}>\n\n{inner}\n\n</region>", True, {"region": True})

    def _compose_container(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        return _Fragment(self._block_join(children).strip(), True)

    def _compose_document(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        return _Fragment(self._block_join(children).strip(), True)

    def _compose_form_control(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        inner = self._inline_join(children).strip()
        self._count("form_controls")
        return _Fragment(
            _generic_element(node, inner),
            bool(inner),
            {"checkbox": node.attributes.get("type") == "checkbox"},
        )

    def _compose_unknown_element(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        """Generic preservation for custom and future elements (INV-10)."""
        inner = self._block_join(children).strip()
        self._count("unknown_elements")
        return _Fragment(_generic_element(node, inner), True)

    def _compose_raw(self, node: IRNode, _children: list[_Fragment]) -> _Fragment:
        """Render a preserved fragment: verbatim for fidelity, a label for agents.

        Inline SVG dominates modern pages, and its payload is path coordinates:
        on a measured publisher page these fragments were 63% of the document and
        carried essentially no readable signal.  The agent profile therefore emits
        the fragment's *identity* -- tag, accessible label, size, location --
        instead of its bytes.  The node is still counted, still labelled and still
        one emitted element, so the parity and accounting gates are unaffected;
        the verbatim bytes remain available from the fidelity profile.
        """
        self._count("raw_fragments")
        if not self._agent_profile:
            return _Fragment(
                f'<raw-html tag="{_attr(node.tag_name)}" source_xpath="{_attr(node.source_xpath)}">\n'
                f"{_escape_block(node.text)}\n</raw-html>",
                True,
            )
        label = _accessible_label(node)
        attributes = [f'tag="{_attr(node.tag_name)}"']
        if label:
            attributes.append(f'label="{_attr(label)}"')
        attributes.append(f'chars="{len(node.text)}"')
        return _Fragment(f"<raw {' '.join(attributes)} />", True)

    # -- media -------------------------------------------------------------- #

    def _compose_media(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        record = self._media.get(node.media_id)
        if record is None:
            return _Fragment(self._block_join(children).strip(), True)
        self._count(f"media_{record.kind.value}")
        return _Fragment(self._media_markup(record, self._block_join(children).strip()), True)

    def _compose_embed(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        record = self._media.get(node.media_id)
        if record is None:
            return _Fragment(self._block_join(children).strip(), True)
        self._count(f"media_{record.kind.value}")
        return _Fragment(self._media_markup(record, self._block_join(children).strip()), True)

    def _media_markup(self, record: MediaRecord, fallback: str) -> str:
        """Emit the human-readable form plus the machine-readable media record."""
        target = record.resolved_src or record.src
        lines: list[str] = []
        if record.kind.value == "image" and self._extract.emit_human_media_markdown and target:
            title = f' "{_attr(record.title)}"' if record.title else ""
            lines.append(f"![{_escape_inline(record.alt)}]({_encode_target(target)}{title})")
        if self._agent_profile:
            # One resolved target, no XPath, and no restatement of the alt/title
            # the Markdown image already carries.
            attributes = {
                "src": target if not lines else "",
                "width": record.width,
                "height": record.height,
                "type": record.mime_type,
                "poster": record.poster,
                "label": record.accessible_label,
            }
        else:
            attributes = {
                "src": record.src,
                "resolved_src": record.resolved_src,
                "alt": record.alt,
                "title": record.title,
                "width": record.width,
                "height": record.height,
                "type": record.mime_type,
                "poster": record.poster,
                "label": record.accessible_label,
                "source_xpath": record.source_xpath,
            }
        rendered = " ".join(
            f'{name}="{_attr(value)}"' for name, value in attributes.items() if value
        )
        children_extra = bool(record.sources or record.tracks)
        if (
            self._agent_profile
            and lines
            and not children_extra
            and not any(
                (record.width, record.height, record.mime_type, record.poster,
                 record.accessible_label, record.sources, record.tracks)
            )
        ):
            # ``![alt](src "title")`` already states everything this record holds.
            return lines[0]
        tag = f"media:{record.kind.value}"
        children_markup: list[str] = []
        for source in record.sources:
            payload = " ".join(f'{key}="{_attr(value)}"' for key, value in sorted(source.items()) if value)
            children_markup.append(f"  <source {payload} />")
        for track in record.tracks:
            payload = " ".join(f'{key}="{_attr(value)}"' for key, value in sorted(track.items()) if value)
            children_markup.append(f"  <track {payload} />")
        if children_markup or fallback:
            body = "\n".join(children_markup)
            if fallback:
                body = f"{body}\n  {fallback}" if body else f"  {fallback}"
            lines.append(f"<{tag} {rendered}>\n{body}\n</{tag}>")
        else:
            lines.append(f"<{tag} {rendered} />")
        return "\n\n".join(lines)

    # -- tables ------------------------------------------------------------- #

    def _compose_table_cell(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        text = self._block_join(children).strip()
        complex_cell = (
            "\n" in text
            or int(node.attributes.get("colspan", "1") or 1) > 1
            or int(node.attributes.get("rowspan", "1") or 1) > 1
        )
        return _Fragment(
            text.replace("\n", " "),
            False,
            {"cell": True, "header": node.markdown_hint == "header", "complex": complex_cell},
        )

    def _compose_table_row(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        cells = [fragment for fragment in children if fragment.data.get("cell")]
        return _Fragment(
            " | ".join(fragment.text for fragment in cells),
            True,
            {
                "row": {
                    "cells": [fragment.text for fragment in cells],
                    "header": bool(cells) and all(fragment.data.get("header") for fragment in cells),
                },
                "complex": any(fragment.data.get("complex") for fragment in cells),
            },
        )

    def _compose_table_section(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        rows = [fragment.data["row"] for fragment in children if "row" in fragment.data]
        rows.extend(row for fragment in children for row in fragment.data.get("rows", ()))
        return _Fragment(
            "",
            True,
            {
                "rows": rows,
                "complex": any(fragment.data.get("complex") for fragment in children),
            },
        )

    def _compose_table_caption(self, _node: IRNode, children: list[_Fragment]) -> _Fragment:
        return _Fragment(self._inline_join(children).strip(), True, {"caption": True})

    def _compose_table(self, node: IRNode, children: list[_Fragment]) -> _Fragment:
        """Render a table, degrading to HTML rather than corrupting semantics.

        GitHub-flavoured Markdown cannot express ``rowspan``/``colspan`` or block
        content inside a cell.  When either is present the table is emitted as
        HTML embedded in Markdown; flattening it into prose is forbidden by the
        loss-accounting contract (plan section 9.4).
        """
        self._count("tables")
        rows: list[dict[str, Any]] = []
        caption = ""
        complex_table = False
        for fragment in children:
            if fragment.data.get("caption"):
                caption = fragment.text
            if "row" in fragment.data:
                rows.append(fragment.data["row"])
            rows.extend(fragment.data.get("rows", ()))
            complex_table = complex_table or bool(fragment.data.get("complex"))

        if not rows:
            return _Fragment(_ir_to_html(node), True)
        width = max(len(row["cells"]) for row in rows)
        ragged = any(len(row["cells"]) != width for row in rows)
        if complex_table or ragged:
            self._count("tables_html_fallback")
            markup = _ir_to_html(node)
            return _Fragment(f"{caption_line(caption)}{markup}", True)

        header = rows[0] if rows[0]["header"] else {"cells": [""] * width}
        body = rows[1:] if rows[0]["header"] else rows
        lines = [
            "| " + " | ".join(_cell(text) for text in _pad(header["cells"], width)) + " |",
            "| " + " | ".join("---" for _ in range(width)) + " |",
        ]
        lines.extend(
            "| " + " | ".join(_cell(text) for text in _pad(row["cells"], width)) + " |" for row in body
        )
        return _Fragment(f"{caption_line(caption)}" + "\n".join(lines), True)

    # ------------------------------------------------------------------ #
    # Joining helpers
    # ------------------------------------------------------------------ #

    def _inline_join(self, children: list[_Fragment]) -> str:
        """Concatenate child fragments as inline content."""
        return "".join(fragment.text for fragment in children)

    def _block_join(self, children: list[_Fragment]) -> str:
        """Join children, flushing runs of inline fragments into paragraphs."""
        blocks: list[str] = []
        buffer: list[str] = []
        for fragment in children:
            if fragment.is_block:
                if buffer:
                    flushed = "".join(buffer).strip()
                    if flushed:
                        blocks.append(flushed)
                    buffer = []
                if fragment.text.strip():
                    blocks.append(fragment.text)
            else:
                buffer.append(fragment.text)
        if buffer:
            flushed = "".join(buffer).strip()
            if flushed:
                blocks.append(flushed)
        return "\n\n".join(blocks)

    def _count(self, key: str, amount: int = 1) -> None:
        """Increment one serialized-inventory counter."""
        self._inventory[key] = self._inventory.get(key, 0) + amount

    # ------------------------------------------------------------------ #
    # Document furniture
    # ------------------------------------------------------------------ #

    def _front_matter(self, page: PageIR) -> str:
        """Emit YAML front matter (plan section 15).

        ``captured_at`` is the only volatile field; the determinism validator
        excludes it explicitly rather than pretending builds are timeless.
        """
        if self._agent_profile:
            # ``title``/``url``/``description`` mirrors the front matter Anthropic
            # publishes on its own documentation pages when they are served as
            # Markdown -- the closest thing to a reference format for a document
            # written to be read by a model.  Identity hashes and build versions
            # are recomputable from the manifest, so they buy nothing here.
            compact: list[tuple[str, str]] = [
                ("title", page.title),
                ("url", page.canonical_uri),
            ]
            if page.document_metadata.description:
                compact.append(("description", page.document_metadata.description))
            if page.document_metadata.lang:
                compact.append(("lang", page.document_metadata.lang))
            compact.append(("retrieved", page.provenance.captured_at))
            lines = ["---"]
            lines.extend(f"{name}: {_yaml_scalar(value)}" for name, value in compact)
            lines.append("---")
            return "\n".join(lines)

        fields: list[tuple[str, str]] = [
            ("source_url", page.source_uri),
            ("canonical_url", page.canonical_uri),
            ("page_id", page.page_id),
            ("title", page.title),
            ("lang", page.document_metadata.lang),
            ("content_hash", page.content_hash),
            ("structure_hash", page.structure_hash),
            ("output_path", page.output_path),
            ("builder_version", page.provenance.builder_version),
            ("parser_profile", page.provenance.parser_profile),
            ("acquisition_tier", page.fetch_metadata.tier),
            ("config_fingerprint", page.provenance.config_fingerprint),
            ("captured_at", page.provenance.captured_at),
        ]
        lines = ["---"]
        lines.extend(f"{name}: {_yaml_scalar(value)}" for name, value in fields)
        lines.append("---")
        return "\n".join(lines)

    def _page_metadata_block(self, page: PageIR) -> str:
        """Emit the machine-readable page metadata block."""
        metadata = page.document_metadata
        entries: list[str] = []
        if self._agent_profile:
            # The description is already in the front matter and the OpenGraph
            # pairs restate the title and description; repeating them is the
            # redundancy that context engineering explicitly warns against.
            # Structured data is different: it carries entities and relations
            # nothing else in the document states, so it survives when compact.
            for item in page.structured_data:
                if item.get("source") != "head":
                    continue
                payload = _json_block(item.get("value"))
                if len(payload) > _AGENT_STRUCTURED_DATA_LIMIT:
                    continue
                entries.append(f'<structured-data format="{_attr(str(item.get("format", "")))}">')
                entries.append(payload)
                entries.append("</structured-data>")
            return "\n".join(entries)
        if metadata.description:
            entries.append(f'  <description>{_escape_block(metadata.description)}</description>')
        for name, value in sorted(metadata.opengraph.items()):
            entries.append(f'  <meta property="{_attr(name)}" content="{_attr(value)}" />')
        if metadata.canonical_link:
            entries.append(f'  <link rel="canonical" href="{_attr(metadata.canonical_link)}" />')
        if metadata.robots:
            entries.append(f'  <meta name="robots" content="{_attr(metadata.robots)}" />')
        for item in page.structured_data:
            # Head-declared payloads have no body IR node, so they are surfaced
            # here rather than being lost between the head scan and the walk.
            if item.get("source") != "head":
                continue
            entries.append(f'  <structured-data format="{_attr(str(item.get("format", "")))}">')
            entries.extend(f"  {line}" for line in _json_block(item.get("value")).split("\n"))
            entries.append("  </structured-data>")
        if not entries:
            return ""
        body = "\n".join(entries)
        return f"<page-metadata>\n{body}\n</page-metadata>"

    def _link_section(self, page: PageIR) -> str:
        """Emit the outgoing-link section and its machine-readable map."""
        lines = ["## Outgoing Links", "", "<link-map>"]
        for link in page.outgoing_links:
            attributes = [
                f'target="{_attr(link.resolved_uri or link.target_uri)}"',
                f'text="{_attr(link.anchor_text)}"',
                f'region="{_attr(link.source_region.value)}"',
            ]
            if link.rel:
                attributes.append(f'rel="{_attr(link.rel)}"')
            if link.target_page_id:
                attributes.append(f'page_id="{_attr(link.target_page_id)}"')
            attributes.append(f'internal="{str(link.is_internal).lower()}"')
            lines.append(f"  <link {' '.join(attributes)} />")
        lines.append("</link-map>")
        return "\n".join(lines)

    def _diagnostics_section(self, page: PageIR) -> str:
        """Emit the loss-accounting ledger (plan section 15)."""
        diagnostics = page.diagnostics
        lines = [
            "## Extraction Diagnostics",
            "",
            f"- captured_content_nodes: {diagnostics.captured_content_nodes}",
            f"- normalized_nodes: {diagnostics.normalized_nodes}",
            f"- media_referenced_nodes: {diagnostics.media_referenced_nodes}",
            f"- raw_preserved_nodes: {diagnostics.raw_preserved_nodes}",
            f"- rejected_nodes: {diagnostics.rejected_nodes}",
            f"- silent_drop_count: {diagnostics.silent_drop_count}",
        ]
        if diagnostics.rejections:
            lines.extend(["", "<rejections>"])
            lines.extend(
                f'  <node id="{_attr(item["node_id"])}" tag="{_attr(item["tag_name"])}" '
                f'source_xpath="{_attr(item["source_xpath"])}" reason="{_attr(item["reason"])}" />'
                for item in diagnostics.rejections
            )
            lines.append("</rejections>")
        if diagnostics.warnings:
            lines.extend(["", *(f"- warning: {warning}" for warning in diagnostics.warnings)])
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Module-level helpers
# --------------------------------------------------------------------------- #


def render_page(page: PageIR, config: BuilderConfig) -> SerializedPage:
    """Convenience wrapper rendering one page with a fresh serializer."""
    return MarkdownSerializer(config).render(page)


def caption_line(caption: str) -> str:
    """Return a rendered table caption block, or an empty string."""
    return f"*{caption}*\n\n" if caption else ""


def _pad(cells: list[str], width: int) -> list[str]:
    """Right-pad a cell list to ``width`` entries."""
    return [*cells, *([""] * (width - len(cells)))]


def _cell(text: str) -> str:
    """Escape and normalise a table cell payload.

    Pipes are escaped here rather than in the general text escaper: a pipe only
    carries structural meaning inside a GFM table, so escaping it everywhere
    would litter ordinary headings and prose with stray backslashes.
    """
    return text.replace("|", r"\|").strip() or " "


def _escape_inline(text: str) -> str:
    """Escape Markdown-significant characters in inline text.

    Escaping is deliberately minimal.  Over-escaping is not the "safe" choice: it
    changes what the reader sees, and prose peppered with ``\\<`` and ``\\>``
    both reads worse and tokenises worse than the text it came from.
    """
    if not text:
        return ""
    escaped = _AMBIGUOUS_ANGLE.sub("\\<", text.translate(_ESCAPES))
    stripped = escaped.lstrip()
    if stripped[:1] in {"#", "+", "="} or stripped[:2] in {"- "}:
        escaped = escaped.replace(stripped[:1], f"\\{stripped[:1]}", 1)
    return escaped


def _escape_block(text: str) -> str:
    """Escape a raw fragment so it cannot terminate its container."""
    return text.replace("</raw-html>", "&lt;/raw-html&gt;").replace("\r\n", "\n")


def _attr(value: str) -> str:
    """Escape a value for use inside a double-quoted extension attribute."""
    return (
        (value or "")
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", " ")
    )


def _encode_target(url: str) -> str:
    """Wrap a link target in angle brackets when it contains Markdown-hostile characters."""
    if any(char in url for char in " ()<>"):
        return f"<{url.replace('<', '%3C').replace('>', '%3E')}>"
    return url


def _yaml_scalar(value: str) -> str:
    """Emit a YAML scalar that round-trips for any string content."""
    text = value or ""
    if text == "":
        return '""'
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


#: Elements inside a preserved fragment that carry its accessible name.
_LABEL_ELEMENTS = ("title", "desc", "figcaption")


def _accessible_label(node: IRNode) -> str:
    """Return the accessible name of a preserved fragment, if it declares one.

    An inline ``<svg>`` icon is meaningless as path data but perfectly meaningful
    as its ``<title>`` or ``aria-label`` -- "Search", "Close menu".  Lifting that
    string is what turns a discarded blob into a usable token.
    """
    for attribute in ("aria-label", "alttext", "title"):
        value = node.attributes.get(attribute, "").strip()
        if value:
            return value
    for element in _LABEL_ELEMENTS:
        opening = f"<{element}"
        start = node.text.find(opening)
        if start < 0:
            continue
        content_start = node.text.find(">", start)
        content_end = node.text.find(f"</{element}>", content_start)
        if content_start < 0 or content_end < 0:
            continue
        text = " ".join(node.text[content_start + 1 : content_end].split())
        if text:
            return text
    return ""


def _json_block(value: object) -> str:
    """Render a structured-data payload as deterministic, indented JSON."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _longest_backtick_run(text: str) -> int:
    """Return the length of the longest consecutive backtick run in ``text``."""
    longest = current = 0
    for char in text:
        current = current + 1 if char == "`" else 0
        longest = max(longest, current)
    return longest


def _ir_text(node: IRNode) -> str:
    """Return the concatenated verbatim text of an IR subtree."""
    return "".join(child.text for child in node.walk() if child.text and child.kind is NodeKind.TEXT)


def _generic_element(node: IRNode, inner: str) -> str:
    """Render an unknown/custom element as a deterministic extension block."""
    attributes = " ".join(
        f'{name}="{_attr(value)}"' for name, value in sorted(node.attributes.items()) if value
    )
    head = f'<dom:element tag="{_attr(node.tag_name)}"'
    if attributes:
        head = f"{head} {attributes}"
    if not inner:
        return f"{head} />"
    return f"{head}>\n{inner}\n</dom:element>"


def _ir_to_html(node: IRNode) -> str:
    """Re-serialise an IR subtree to HTML for the complex-table fallback."""
    chunks: list[str] = []
    stack: list[tuple[IRNode, bool]] = [(node, False)]
    while stack:
        current, closing = stack.pop()
        if closing:
            chunks.append(f"</{current.tag_name}>")
            continue
        if current.kind is NodeKind.TEXT:
            if current.markdown_hint == "whitespace":
                continue
            chunks.append(current.text.replace("&", "&amp;").replace("<", "&lt;"))
            continue
        if current.kind is NodeKind.COMMENT:
            continue
        attributes = "".join(
            f' {name}="{_attr(value)}"'
            for name, value in sorted(current.attributes.items())
            if not name.startswith(("resolved_", "template_fingerprint"))
        )
        chunks.append(f"<{current.tag_name}{attributes}>")
        stack.append((current, True))
        stack.extend((child, False) for child in reversed(current.children))
    return "".join(chunks)
