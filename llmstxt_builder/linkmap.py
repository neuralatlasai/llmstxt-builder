"""Site link graph construction and serialization.

Module role
-----------
Implements plan section 18.  The graph is stored as an **adjacency list**:
``O(V + E)`` space for ``V`` pages and ``E`` edges.  An adjacency matrix would
cost ``O(V^2)`` -- at 90,000 pages that is 8.1e9 cells for a graph whose real
density is a few dozen edges per page, so the matrix form is rejected outright.

Secondary product
-----------------
In-degree is computed while inserting edges and is reused by
:mod:`llmstxt_builder.llmstxt` to order navigation links by structural
importance.  This is a byproduct of a pass we already make, not an extra one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .model import LinkRecord, PageIR

__all__ = ["LinkGraph"]


@dataclass(slots=True)
class LinkGraph:
    """Directed graph of accepted pages and the hyperlinks between them."""

    #: canonical URI -> page id
    page_ids: dict[str, str] = field(default_factory=dict)
    #: page id -> canonical URI
    canonical_uris: dict[str, str] = field(default_factory=dict)
    #: page id -> output path
    output_paths: dict[str, str] = field(default_factory=dict)
    #: page id -> title
    titles: dict[str, str] = field(default_factory=dict)
    #: page id -> ordered outgoing edges
    edges: dict[str, list[LinkRecord]] = field(default_factory=dict)
    #: page id -> number of distinct internal pages linking to it
    in_degree: dict[str, int] = field(default_factory=dict)

    # -- construction ------------------------------------------------------ #

    def register_page(self, page: PageIR) -> None:
        """Register a page as a graph vertex (idempotent)."""
        self.page_ids[page.canonical_uri] = page.page_id
        self.canonical_uris[page.page_id] = page.canonical_uri
        self.output_paths[page.page_id] = page.output_path
        self.titles[page.page_id] = page.title
        self.in_degree.setdefault(page.page_id, 0)

    def add_edges(self, page_id: str, links: list[LinkRecord]) -> None:
        """Attach one page's outgoing edges."""
        self.edges[page_id] = links

    def finalize(self) -> None:
        """Compute in-degree once every vertex is known.

        ``target_page_id`` and ``is_internal`` are already deterministic
        page-local facts (the page id is a pure function of the canonical URI,
        and "internal" means "inside the crawl scope"), so this pass only has to
        aggregate degrees.  Self-links and repeated links to the same target
        count once, which is what makes in-degree a usable importance signal
        rather than a menu-repetition artifact.
        """
        self.in_degree = dict.fromkeys(self.canonical_uris, 0)
        for page_id, links in self.edges.items():
            seen: set[str] = set()
            for link in links:
                target_id = link.target_page_id
                if not target_id or target_id == page_id or target_id in seen:
                    continue
                if target_id not in self.canonical_uris:
                    continue
                seen.add(target_id)
                self.in_degree[target_id] = self.in_degree.get(target_id, 0) + 1

    # -- queries ----------------------------------------------------------- #

    @property
    def edge_count(self) -> int:
        """Total number of stored edges."""
        return sum(len(links) for links in self.edges.values())

    def broken_internal_links(self, known_paths: set[str]) -> list[tuple[str, str]]:
        """Return edges pointing at a known page whose artifact was not published.

        Only targets that *are* vertices of this build are checked.  Links to
        in-scope pages that were never crawled (depth or page-count bounds,
        ``recursive=false``) are reported separately by :meth:`dangling_links`
        as warnings -- treating them as failures would make every bounded crawl
        fail by construction.
        """
        broken: list[tuple[str, str]] = []
        for page_id, links in sorted(self.edges.items()):
            for link in links:
                target = link.target_page_id
                if not target or target not in self.output_paths:
                    continue
                if self.output_paths[target] not in known_paths:
                    broken.append((page_id, link.resolved_uri))
        return broken

    def dangling_links(self) -> int:
        """Return the number of in-scope edges whose target was never published."""
        return sum(
            1
            for links in self.edges.values()
            for link in links
            if link.is_internal and link.target_page_id not in self.canonical_uris
        )

    def importance(self, page_id: str) -> tuple[int, str]:
        """Return a deterministic ordering key: in-degree descending, then URI."""
        return -self.in_degree.get(page_id, 0), self.canonical_uris.get(page_id, "")

    # -- serialization ----------------------------------------------------- #

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON document written to ``link-map.json``."""
        return {
            "schema": "llmstxt-builder/link-map/1",
            "vertex_count": len(self.canonical_uris),
            "edge_count": self.edge_count,
            "pages": [
                {
                    "page_id": page_id,
                    "canonical_uri": self.canonical_uris[page_id],
                    "output_path": self.output_paths.get(page_id, ""),
                    "title": self.titles.get(page_id, ""),
                    "in_degree": self.in_degree.get(page_id, 0),
                    "out_degree": len(self.edges.get(page_id, ())),
                }
                for page_id in sorted(self.canonical_uris, key=lambda item: self.canonical_uris[item])
            ],
            "adjacency": {
                page_id: [link.to_dict() for link in self.edges[page_id]]
                for page_id in sorted(self.edges)
            },
        }

    def to_json(self) -> str:
        """Return the link map as deterministic, human-diffable JSON."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
