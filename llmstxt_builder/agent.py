"""Agent-facing document adapter over the generated corpus.

Module role
-----------
Implements plan sections 25 and 26.  The core compiler must not depend on any
agent framework, embedding model or vector store (plan section 35), so this
module is a thin, dependency-free *boundary*: it turns published artifacts into
neutral :class:`Document` records that any framework can ingest.

Retrieval shape
---------------
The llms.txt workflow is deliberately two-stage: inspect the index, select
relevant links, then fetch the detailed Markdown on demand.  :meth:`navigate`
implements stage one over the generated index and :meth:`documents` implements
stage two, so an agent never has to load the entire corpus into context.

AEO without corrupting fidelity
-------------------------------
Region weighting happens *here*, at retrieval time, over a fully preserved
document.  Boilerplate is down-weighted, never deleted, which keeps ranking
preference separate from source extraction (plan section 26).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .urlkit import page_id_for

__all__ = ["Document", "DocumentAdapter", "REGION_WEIGHTS", "parse_front_matter"]

#: Retrieval weights applied to regions: main content outranks repeated chrome.
#: These are ranking hints only; every region is present in the source document.
REGION_WEIGHTS: dict[str, float] = {
    "main": 1.0,
    "article": 1.0,
    "region": 0.8,
    "complementary": 0.5,
    "search": 0.4,
    "form": 0.4,
    "dialog": 0.4,
    "banner": 0.3,
    "navigation": 0.25,
    "contentinfo": 0.2,
    "unspecified": 0.7,
}

_FRONT_MATTER = re.compile(r"\A---\n(?P<body>.*?)\n---\n", re.DOTALL)
_REGION_OPEN = re.compile(r"^<region role=\"(?P<role>[a-z]+)\"[^>]*>\s*$")
_REGION_CLOSE = "</region>"
_HEADING = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<text>.+?)\s*$")
_TOKEN = re.compile(r"[a-z0-9]+")
_LLMS_ITEM = re.compile(r"^-\s+\[(?P<name>[^\]]+)\]\((?P<url>[^)]+)\)(?::\s*(?P<description>.*))?$")


@dataclass(slots=True)
class Document:
    """One retrievable unit of the generated corpus."""

    text: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def weight(self) -> float:
        """Return the retrieval weight implied by this document's region."""
        return REGION_WEIGHTS.get(str(self.metadata.get("region_role", "unspecified")), 0.7)

    def to_dict(self) -> dict[str, Any]:
        """Return a framework-neutral mapping."""
        return {"text": self.text, "metadata": dict(sorted(self.metadata.items()))}


@dataclass(slots=True)
class IndexEntry:
    """One link line parsed from a generated ``llms.txt``."""

    section: str
    name: str
    url: str
    description: str = ""


@dataclass(slots=True)
class DocumentAdapter:
    """Reads a published ``dist/`` tree as agent-consumable documents."""

    root: Path
    docs_dir: str = "docs"
    llms_txt: str = "llms.txt"

    # -- stage one: navigation --------------------------------------------- #

    def index_entries(self) -> list[IndexEntry]:
        """Parse every link line of the root ``llms.txt``."""
        path = self.root / self.llms_txt
        if not path.is_file():
            return []
        entries: list[IndexEntry] = []
        section = ""
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line.startswith("## "):
                section = line[3:].strip()
                continue
            match = _LLMS_ITEM.match(line)
            if match:
                entries.append(
                    IndexEntry(
                        section=section,
                        name=match.group("name"),
                        url=match.group("url").strip("<>"),
                        description=(match.group("description") or "").strip(),
                    )
                )
        return entries

    def navigate(self, query: str, *, limit: int = 5) -> list[IndexEntry]:
        """Rank index entries against ``query`` by lexical overlap.

        A deliberately transparent scorer: the index is small by construction, so
        an agent can afford an exact pass, and a dependency-free default keeps
        embedding-model choice outside the core package.
        """
        terms = set(_TOKEN.findall(query.casefold()))
        if not terms:
            return []
        scored: list[tuple[float, int, IndexEntry]] = []
        for position, entry in enumerate(self.index_entries()):
            haystack = f"{entry.name} {entry.description} {entry.url}".casefold()
            tokens = set(_TOKEN.findall(haystack))
            overlap = len(terms & tokens)
            if not overlap:
                continue
            score = overlap / len(terms) + 0.25 * len(terms & set(_TOKEN.findall(entry.name.casefold())))
            scored.append((-score, position, entry))
        scored.sort()
        return [entry for _, _, entry in scored[:limit]]

    # -- stage two: retrieval ---------------------------------------------- #

    def documents(self, *, by_region: bool = True) -> Iterator[Document]:
        """Yield every published page as one or more documents.

        Parameters
        ----------
        by_region:
            When ``True`` each labelled region becomes its own document, which
            is what makes region weighting usable by a retriever.  When
            ``False`` the whole page is emitted as a single document.
        """
        docs_root = self.root / self.docs_dir
        if not docs_root.is_dir():
            return
        for path in sorted(docs_root.rglob("*.md")):
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError:
                continue
            front_matter, body = parse_front_matter(raw)
            # ``url`` is the agent profile's key (matching the reference doc
            # format); ``canonical_url``/``source_url`` are the fidelity profile's.
            canonical = (
                front_matter.get("url")
                or front_matter.get("canonical_url")
                or front_matter.get("source_url", "")
            )
            base = {
                # The page id is a pure function of the canonical URI, so it is
                # derived rather than read: the compact agent profile omits it
                # from the document, and spending tokens on a value the reader
                # can recompute would be exactly the redundancy to avoid.
                "page_id": front_matter.get("page_id") or (page_id_for(canonical) if canonical else ""),
                "source_url": front_matter.get("source_url") or canonical,
                "canonical_url": canonical,
                "title": front_matter.get("title", ""),
                "content_hash": front_matter.get("content_hash", ""),
                "artifact_path": str(path.relative_to(self.root).as_posix()),
            }
            if not by_region:
                yield Document(text=body, metadata={**base, "region_role": "unspecified"})
                continue
            for role, heading_path, text in _split_regions(body):
                if not text.strip():
                    continue
                yield Document(
                    text=text,
                    metadata={**base, "region_role": role, "heading_path": heading_path},
                )

    def load(self, artifact_path: str) -> Document | None:
        """Load one published artifact by its ``dist``-relative path."""
        path = self.root / artifact_path
        if not path.is_file():
            return None
        front_matter, body = parse_front_matter(path.read_text(encoding="utf-8"))
        return Document(text=body, metadata={**front_matter, "artifact_path": artifact_path})


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def parse_front_matter(markdown: str) -> tuple[dict[str, str], str]:
    """Split a generated document into ``(front_matter, body)``.

    Only the flat ``key: "value"`` form emitted by this package is supported;
    a full YAML parser is unnecessary and would add a dependency to the agent
    boundary.
    """
    match = _FRONT_MATTER.match(markdown)
    if not match:
        return {}, markdown
    fields: dict[str, str] = {}
    for line in match.group("body").split("\n"):
        key, separator, value = line.partition(":")
        if not separator:
            continue
        cleaned = value.strip()
        if cleaned.startswith('"') and cleaned.endswith('"') and len(cleaned) >= 2:
            cleaned = cleaned[1:-1].replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")
        fields[key.strip()] = cleaned
    return fields, markdown[match.end() :]


def _split_regions(body: str) -> Iterator[tuple[str, str, str]]:
    """Yield ``(region_role, heading_path, text)`` for each labelled region.

    Content outside any region is emitted under the ``unspecified`` role so that
    nothing in the published document is unreachable through this adapter.
    """
    role = "unspecified"
    headings: list[str] = []
    buffer: list[str] = []
    depth = 0

    def flush(current_role: str) -> tuple[str, str, str] | None:
        text = "\n".join(buffer).strip()
        buffer.clear()
        return (current_role, " > ".join(headings), text) if text else None

    for line in body.split("\n"):
        opened = _REGION_OPEN.match(line)
        if opened:
            pending = flush(role)
            if pending:
                yield pending
            role = opened.group("role")
            depth += 1
            continue
        if line.strip() == _REGION_CLOSE and depth:
            pending = flush(role)
            if pending:
                yield pending
            depth -= 1
            role = "unspecified"
            continue
        heading = _HEADING.match(line)
        if heading:
            level = len(heading.group("hashes"))
            headings[:] = [*headings[: level - 1], heading.group("text")]
        buffer.append(line)
    pending = flush(role)
    if pending:
        yield pending
