"""Generation of standards-conformant ``llms.txt`` navigation files.

Module role
-----------
Implements plan section 17.  ``llms.txt`` is an *index*, not a crawl dump
(invariant INV-15): H1 title, optional blockquote summary, optional free prose,
then H2 sections of Markdown link lists, each item ``[name](url)`` with an
optional description.

Why hierarchical files
----------------------
A single root file holding 90,000 links defeats the format's purpose: an agent
would have to read a multi-megabyte index before its first useful fetch.  The
v2 proposal supports subpath files, where the most specific applicable file
wins, so oversized sections are spilled into ``<section>/llms.txt`` and the root
keeps a bounded, importance-ordered excerpt plus a pointer.

Ordering
--------
Links are ordered by in-degree descending (structural importance measured on the
site's own link graph), then by canonical URI.  The tie-break makes the output
deterministic even when every page has identical in-degree (invariant INV-11).
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from .config import BuilderConfig, compile_pattern
from .linkmap import LinkGraph
from .model import NodeKind, PageIR

__all__ = ["LlmsTxtEntry", "LlmsTxtBuilder"]

#: Section name reserved by the proposal for secondary material an agent may skip.
OPTIONAL_SECTION = "Optional"

#: Section used for the site root and any page with no path segment to group by.
ROOT_SECTION = "Core"

#: A section holding more than this share of the corpus has not discriminated;
#: :func:`_section_depth` descends past it rather than emitting one giant list.
_DOMINANT_SECTION_RATIO = 0.6

#: Hard cap on a generated description, in characters.
_DESCRIPTION_LIMIT = 200


@dataclass(slots=True)
class LlmsTxtEntry:
    """One rendered link line."""

    page_id: str
    canonical_uri: str
    title: str
    description: str
    output_path: str
    section: str
    sort_key: tuple[int, str] = (0, "")


@dataclass(slots=True)
class LlmsTxtBuilder:
    """Builds the root ``llms.txt`` and any subpath files."""

    config: BuilderConfig
    graph: LinkGraph
    _optional: tuple[object, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        self._optional = tuple(
            compile_pattern(pattern, ignore_case=True)
            for pattern in self.config.site.optional_patterns
        )

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def build(self, pages: list[PageIR]) -> dict[str, str]:
        """Return ``{artifact_relative_path: file_contents}``.

        The root file is always present; subpath files appear only for sections
        that exceed the configured link threshold.
        """
        depth = _section_depth([page.output_path for page in pages])
        entries = [self._entry_for(page, depth) for page in pages]
        sections = self._group(entries)
        artifacts: dict[str, str] = {}

        overflow: dict[str, str] = {}
        if self.config.output.subpath_llms_txt:
            for name, items in sections.items():
                if len(items) <= self.config.output.subpath_link_threshold:
                    continue
                prefix = _common_prefix([entry.output_path for entry in items])
                if not prefix:
                    continue
                path = posixpath.join(self.config.output.docs_dir, prefix, self.config.output.llms_txt)
                artifacts[path] = self._render(
                    title=f"{self._site_title()} — {name}",
                    summary=f"Generated Markdown representations for the {name} section.",
                    notes=(),
                    sections={name: items},
                    base_dir=posixpath.join(self.config.output.docs_dir, prefix),
                    allow_overflow=False,
                )
                overflow[name] = path

        artifacts[self.config.output.llms_txt] = self._render(
            title=self._site_title(),
            summary=self._site_summary(len(entries)),
            notes=self.config.site.notes
            or (
                "The linked resources are generated Markdown representations of the source "
                "website, produced with node-level loss accounting.",
            ),
            sections=sections,
            base_dir="",
            allow_overflow=True,
            overflow=overflow,
        )
        return artifacts

    # ------------------------------------------------------------------ #
    # Entry construction
    # ------------------------------------------------------------------ #

    def _entry_for(self, page: PageIR, depth: int = 0) -> LlmsTxtEntry:
        """Build one link entry, deriving a concise description."""
        return LlmsTxtEntry(
            page_id=page.page_id,
            canonical_uri=page.canonical_uri,
            title=_clean(page.title) or page.canonical_uri,
            description=_clean(self._description_for(page)),
            output_path=page.output_path,
            section=self._section_for(page.canonical_uri, page.output_path, depth),
            sort_key=self.graph.importance(page.page_id),
        )

    def _description_for(self, page: PageIR) -> str:
        """Return the page description: meta description, else first paragraph."""
        if page.document_metadata.description:
            return _truncate(page.document_metadata.description, _DESCRIPTION_LIMIT)
        if page.document_metadata.opengraph.get("og:description"):
            return _truncate(page.document_metadata.opengraph["og:description"], _DESCRIPTION_LIMIT)
        for node in page.root.walk():
            if node.kind is NodeKind.PARAGRAPH:
                text = node.text_content().strip()
                if len(text) >= 40:
                    return _truncate(text, _DESCRIPTION_LIMIT)
        return ""

    def _section_for(self, canonical_uri: str, output_path: str, depth: int = 0) -> str:
        """Assign a page to an H2 section.

        Grouping follows the *mirror* layout rather than the source URL, so the
        sections an agent sees match the directory structure it will navigate.
        Optional-material patterns are still matched against the source path,
        because that is where the semantic signal lives (``/legal/``, ``/terms/``).
        """
        for pattern in self._optional:
            if pattern.search(urlsplit(canonical_uri).path):  # type: ignore[attr-defined]
                return OPTIONAL_SECTION
        segments = [segment for segment in output_path.split("/") if segment]
        if len(segments) <= depth + 1:
            return ROOT_SECTION
        return _title_case(segments[depth])

    def _group(self, entries: list[LlmsTxtEntry]) -> dict[str, list[LlmsTxtEntry]]:
        """Group entries into ordered sections."""
        grouped: dict[str, list[LlmsTxtEntry]] = {}
        for entry in entries:
            grouped.setdefault(entry.section, []).append(entry)
        for items in grouped.values():
            items.sort(key=lambda item: (item.sort_key, item.output_path))

        preferred = list(self.config.site.section_order)
        def order(name: str) -> tuple[int, int, str]:
            if name == OPTIONAL_SECTION:
                return (3, 0, name)
            if name in preferred:
                return (0, preferred.index(name), name)
            if name == ROOT_SECTION:
                return (1, 0, name)
            return (2, 0, name.casefold())

        return {name: grouped[name] for name in sorted(grouped, key=order)}

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #

    def _render(
        self,
        *,
        title: str,
        summary: str,
        notes: tuple[str, ...],
        sections: dict[str, list[LlmsTxtEntry]],
        base_dir: str,
        allow_overflow: bool,
        overflow: dict[str, str] | None = None,
    ) -> str:
        """Render one ``llms.txt`` document."""
        lines: list[str] = [f"# {title}", ""]
        if summary:
            lines.extend([f"> {summary}", ""])
        for note in notes:
            lines.extend([note, ""])
        # The rights statement sits in the free-prose block, before the link
        # lists: an agent that stops reading early should still have seen it.
        if self.config.site.content_rights:
            lines.extend([self.config.site.content_rights.strip(), ""])

        limit = self.config.output.max_links_per_section
        for name, items in sections.items():
            lines.append(f"## {name}")
            lines.append("")
            # A section is truncated only when the remainder is reachable through
            # a spilled subpath index.  Otherwise every entry is listed: an index
            # that silently omits pages is the navigation-layer equivalent of
            # silent content loss, and the format requires every list item to
            # carry a hyperlink, so a bare "N more pages" line is not an option.
            spilled = overflow.get(name, "") if (allow_overflow and overflow) else ""
            visible = items[:limit] if spilled else items
            for entry in visible:
                target = self._link_target(entry.output_path, base_dir)
                suffix = f": {entry.description}" if entry.description else ""
                lines.append(f"- [{_escape_label(entry.title)}]({target}){suffix}")
            if spilled:
                lines.append(
                    f"- [{_escape_label(name)} index]"
                    f"({self._link_target(spilled, base_dir, docs_relative=False)}): "
                    f"Complete {name} index covering all {len(items)} pages."
                )
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _link_target(self, output_path: str, base_dir: str, *, docs_relative: bool = True) -> str:
        """Return the URL used for one link line.

        Absolute URLs are emitted when ``output.public_base_url`` names the
        origin the mirror will be served from -- the form an agent fetching the
        live site needs.  Otherwise repository-relative paths are emitted, which
        resolve both inside ``dist/`` and when that directory is served
        statically.
        """
        public = self.config.output.public_base_url
        if public:
            base = public if public.endswith("/") else f"{public}/"
            return urljoin(base, output_path if docs_relative else output_path)
        path = posixpath.join(self.config.output.docs_dir, output_path) if docs_relative else output_path
        if base_dir and path.startswith(f"{base_dir}/"):
            return path[len(base_dir) + 1 :]
        return path

    def _site_title(self) -> str:
        """Return the configured site title, or derive one from the seeds."""
        if self.config.site.title:
            return self.config.site.title
        for uri in sorted(self.graph.canonical_uris.values()):
            host = urlsplit(uri).hostname
            if host:
                return host
        return "Generated Documentation"

    def _site_summary(self, page_count: int) -> str:
        """Return the configured summary, or a factual generated one."""
        if self.config.site.summary:
            return self.config.site.summary
        return (
            f"Agent-consumable Markdown representation of {page_count} page(s), generated with "
            "node-level loss accounting and deterministic output."
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _section_depth(paths: list[str], *, limit: int = 3) -> int:
    """Return the shallowest path depth at which the corpus actually branches.

    A repository published under a single top directory (``chapters/…``) would
    otherwise collapse into one giant H2 section, which defeats the purpose of an
    index.  Descending to the first level that discriminates produces sections
    that match how the corpus is actually organised.
    """
    split = [[segment for segment in path.split("/") if segment] for path in paths]
    interior = [segments for segments in split if len(segments) > 1]
    if len(interior) < 2:
        return 0
    total = len(interior)
    chosen = 0
    for depth in range(limit):
        candidates = [segments[depth] for segments in interior if len(segments) > depth + 1]
        if not candidates:
            break
        counts: dict[str, int] = {}
        for segment in candidates:
            counts[segment] = counts.get(segment, 0) + 1
        chosen = depth
        # A level where one bucket swallows nearly everything has not really
        # discriminated; descend until the split is informative.
        if max(counts.values()) <= _DOMINANT_SECTION_RATIO * total:
            break
    return chosen


def _common_prefix(paths: list[str]) -> str:
    """Return the longest shared directory prefix of ``paths``."""
    if not paths:
        return ""
    split = [path.split("/")[:-1] for path in paths]
    shortest = min(split, key=len)
    prefix: list[str] = []
    for index, segment in enumerate(shortest):
        if all(item[index] == segment for item in split):
            prefix.append(segment)
        else:
            break
    return "/".join(prefix)


def _title_case(segment: str) -> str:
    """Convert a URL path segment into a human section title."""
    words = segment.replace("_", "-").split("-")
    return " ".join(word[:1].upper() + word[1:] if word else "" for word in words).strip() or segment


def _clean(text: str) -> str:
    """Collapse whitespace and strip control characters."""
    return " ".join((text or "").split())


def _truncate(text: str, limit: int) -> str:
    """Truncate at a word boundary with an ellipsis."""
    cleaned = _clean(text)
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[:limit].rsplit(" ", 1)[0]
    return f"{cut}…"


def _escape_label(text: str) -> str:
    """Escape Markdown link-label delimiters."""
    return text.replace("[", "\\[").replace("]", "\\]")
