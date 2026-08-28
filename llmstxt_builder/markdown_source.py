"""Markdown source ingestion.

Module role
-----------
Extends the input surface of plan section 1 ("local static-site/build directory,
mixed HTML/document assets") to documentation repositories, whose source of truth
is Markdown rather than HTML.

Design decision: convert, do not fork the pipeline
--------------------------------------------------
Markdown is rendered to HTML and then handed to the *existing* DOM walk.  The
alternative -- a second, Markdown-specific extractor emitting PageIR directly --
was rejected because it would duplicate every semantic family, every accounting
rule and every determinism guarantee, and the two implementations would drift.
With this design a Markdown repository gets exactly the same node-level loss
accounting, the same validation gates and the same deterministic output as a
crawled website, for one module of code.

Front matter
------------
Documentation repositories routinely carry YAML front matter.  It is stripped
before rendering and merged into the document metadata, so a declared ``title``
or ``description`` reaches ``llms.txt`` instead of appearing as a stray table at
the top of the page.

Renderer selection
------------------
``markdown-it-py`` (CommonMark-compliant) is preferred, then ``markdown``, then
``mistune``.  When none is installed a compact built-in renderer covering the
CommonMark block constructs is used, so the feature never hard-fails on a
missing optional dependency.
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass
from typing import Any

__all__ = ["MARKDOWN_EXTENSIONS", "MarkdownDocument", "is_markdown_path", "load_markdown"]

#: File extensions treated as Markdown sources.
MARKDOWN_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".mdown", ".mkd", ".mdx"})

_FRONT_MATTER = re.compile(r"\A---\r?\n(?P<body>.*?)\r?\n---\r?\n", re.DOTALL)
_SETEXT_H1 = re.compile(r"\A\s*#\s+(?P<title>.+?)\s*$", re.MULTILINE)


@dataclass(slots=True)
class MarkdownDocument:
    """A Markdown source rendered to HTML, with its front matter separated."""

    html: str
    front_matter: dict[str, str]
    renderer: str
    title: str = ""

    @property
    def description(self) -> str:
        """Declared description or summary, if the front matter carries one."""
        return self.front_matter.get("description") or self.front_matter.get("summary", "")


def is_markdown_path(path: str) -> bool:
    """Return whether ``path`` names a Markdown source file."""
    lowered = path.lower()
    return any(lowered.endswith(extension) for extension in MARKDOWN_EXTENSIONS)


def load_markdown(text: str, *, title_fallback: str = "") -> MarkdownDocument:
    """Split front matter from ``text`` and render the body to HTML.

    The rendered HTML is wrapped in a minimal document whose ``<head>`` carries
    the front-matter title and description, so the standard head-metadata scan
    picks them up with no Markdown-specific branching downstream.
    """
    front_matter, body = _split_front_matter(text)
    rendered, renderer = _render(body)
    title = front_matter.get("title") or _first_heading(body) or title_fallback
    description = front_matter.get("description") or front_matter.get("summary", "")

    head = [f"<title>{html_module.escape(title)}</title>"] if title else []
    if description:
        head.append(f'<meta name="description" content="{html_module.escape(description)}">')
    for name, value in sorted(front_matter.items()):
        if name in {"title", "description", "summary"}:
            continue
        head.append(
            f'<meta name="{html_module.escape(name)}" content="{html_module.escape(value)}">'
        )
    document = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"{''.join(head)}</head><body><main>{rendered}</main></body></html>"
    )
    return MarkdownDocument(
        html=document, front_matter=front_matter, renderer=renderer, title=title
    )


# --------------------------------------------------------------------------- #
# Front matter
# --------------------------------------------------------------------------- #


def _split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Return ``(front_matter, body)``; the mapping is empty when absent."""
    match = _FRONT_MATTER.match(text)
    if not match:
        return {}, text
    return _parse_front_matter(match.group("body")), text[match.end() :]


def _parse_front_matter(block: str) -> dict[str, str]:
    """Parse a YAML front-matter block into flat string values.

    :mod:`yaml` is used when available; otherwise a flat ``key: value`` parse is
    applied.  Nested structures are stringified rather than dropped -- front
    matter is metadata, and losing it silently would violate the spirit of the
    accounting contract even though it is not a DOM node.
    """
    try:  # pragma: no cover - dependency-dependent branch
        import yaml  # type: ignore[import-untyped]

        parsed: Any = yaml.safe_load(block)
    except Exception:  # pragma: no cover - malformed or missing YAML
        parsed = None
    if isinstance(parsed, dict):
        return {str(key): _scalar(value) for key, value in parsed.items() if value is not None}

    fields: dict[str, str] = {}
    for line in block.split("\n"):
        key, separator, value = line.partition(":")
        if not separator or key.startswith((" ", "-", "#")):
            continue
        fields[key.strip()] = value.strip().strip("\"'")
    return fields


def _scalar(value: Any) -> str:
    """Render a front-matter value as a flat string."""
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{key}={item}" for key, item in sorted(value.items()))
    return str(value)


def _first_heading(body: str) -> str:
    """Return the text of the first ATX H1, if the document opens with one."""
    match = _SETEXT_H1.search(body)
    return match.group("title").strip() if match else ""


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _render(body: str) -> tuple[str, str]:
    """Render Markdown to HTML with the best available engine."""
    for renderer in (_render_markdown_it, _render_python_markdown, _render_mistune):
        rendered = renderer(body)
        if rendered is not None:
            return rendered
    return _render_builtin(body), "builtin"


def _render_markdown_it(body: str) -> tuple[str, str] | None:
    """CommonMark-compliant rendering via ``markdown-it-py``."""
    try:  # pragma: no cover - dependency-dependent branch
        from markdown_it import MarkdownIt  # noqa: PLC0415
    except ImportError:
        return None
    parser = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False})
    parser.enable("table")
    parser.enable("strikethrough")
    return parser.render(body), "markdown-it-py"


def _render_python_markdown(body: str) -> tuple[str, str] | None:
    """Rendering via the ``markdown`` package with the common extensions."""
    try:  # pragma: no cover - dependency-dependent branch
        import markdown  # noqa: PLC0415
    except ImportError:
        return None
    return (
        markdown.markdown(body, extensions=["tables", "fenced_code", "attr_list", "toc"]),
        "python-markdown",
    )


def _render_mistune(body: str) -> tuple[str, str] | None:
    """Rendering via ``mistune``."""
    try:  # pragma: no cover - dependency-dependent branch
        import mistune  # noqa: PLC0415
    except ImportError:
        return None
    return str(mistune.html(body)), "mistune"


def _render_builtin(body: str) -> str:
    """Minimal dependency-free renderer for the CommonMark block constructs.

    Covers ATX headings, fenced code, blockquotes, lists, pipe tables, thematic
    breaks and paragraphs, plus inline code, emphasis, links and images.  It is a
    fallback, not a CommonMark implementation: install ``markdown-it-py`` when
    exact CommonMark semantics matter.
    """
    lines = body.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            language = stripped[3:].strip()
            index += 1
            code: list[str] = []
            while index < len(lines) and not lines[index].strip().startswith(fence):
                code.append(lines[index])
                index += 1
            index += 1
            attribute = f' class="language-{html_module.escape(language)}"' if language else ""
            out.append(f"<pre><code{attribute}>{html_module.escape(chr(10).join(code))}</code></pre>")
            continue

        if not stripped:
            index += 1
            continue

        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            index += 1
            continue

        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            out.append("<hr>")
            index += 1
            continue

        if stripped.startswith(">"):
            quote: list[str] = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(lines[index].strip().lstrip(">").strip())
                index += 1
            out.append(f"<blockquote><p>{_inline(' '.join(quote))}</p></blockquote>")
            continue

        if "|" in stripped and index + 1 < len(lines) and re.fullmatch(
            r"\|?[\s:\-|]+\|?", lines[index + 1].strip()
        ):
            header = _table_row(stripped)
            index += 2
            rows: list[str] = []
            while index < len(lines) and "|" in lines[index]:
                rows.append(_table_row(lines[index].strip(), cell="td"))
                index += 1
            body_rows = "".join(f"<tr>{row}</tr>" for row in rows)
            out.append(f"<table><thead><tr>{header}</tr></thead><tbody>{body_rows}</tbody></table>")
            continue

        bullet = re.match(r"^([-*+]|\d+[.)])\s+", stripped)
        if bullet:
            ordered = bullet.group(1) not in {"-", "*", "+"}
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while index < len(lines) and re.match(r"^\s*([-*+]|\d+[.)])\s+", lines[index]):
                items.append(_inline(re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", lines[index])))
                index += 1
            body_items = "".join(f"<li>{item}</li>" for item in items)
            out.append(f"<{tag}>{body_items}</{tag}>")
            continue

        paragraph: list[str] = []
        while index < len(lines) and lines[index].strip():
            paragraph.append(lines[index].strip())
            index += 1
        out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
    return "".join(out)


def _table_row(line: str, *, cell: str = "th") -> str:
    """Render one pipe-table row."""
    cells = [item.strip() for item in line.strip().strip("|").split("|")]
    return "".join(f"<{cell}>{_inline(item)}</{cell}>" for item in cells)


def _inline(text: str) -> str:
    """Render the inline constructs of the built-in fallback renderer."""
    escaped = html_module.escape(text, quote=False)
    escaped = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)", r'<img alt="\1" src="\2">', escaped)
    escaped = re.sub(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)", r'<a href="\2">\1</a>', escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    return re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
