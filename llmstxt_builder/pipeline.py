"""Build orchestration: frontier, concurrency, incremental reuse, publication.

Module role
-----------
Implements plan sections 5, 19, 20, 22, 24 and the P0-P9 execution plan of
section 28.  Every architectural decision here is chosen so the 10-URL proof of
concept and the 80K-90K-page production regime run the *same* code path
(plan section 29).

Scheduling
----------
Priority-aware breadth-first traversal over a bounded ``asyncio.PriorityQueue``
keyed by ``(depth, discovery_index)``.  BFS is preferred over recursive DFS as
the primary scheduler because it gives predictable depth control, natural
parent/child hierarchy, early coverage of top-level navigation, trivial
partitioning into a concurrent work queue, and no interpreter recursion limit.

Concurrency
-----------
A fixed pool of worker tasks drains the frontier.  One unbounded task per URL is
explicitly rejected: at 90K pages that is 90K live coroutines plus their
buffers, which is avoidable memory pressure and a burst-load hazard for the
target host (plan section 20).

Memory
------
Pages stream through ``fetch -> parse -> IR -> serialize -> persist -> release``.
Only compact global state is retained: the visited set, the frontier, the
manifest, the adjacency list and duplicate fingerprints (plan section 22).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import BuilderConfig
from .dom import parse_document
from .errors import ValidationGateError
from .extract import RULESET_VERSION, Extractor
from .fetch import Fetcher, FetchResult, LocalSource, iso_now
from .hashing import LshIndex, shingles, simhash64, stable_digest
from .linkmap import LinkGraph
from .llmstxt import LlmsTxtBuilder
from .manifest import BuildManifest, ManifestEntry, atomic_write_text
from .markdown_source import load_markdown
from .model import (
    DocumentMetadata,
    FetchMetadata,
    IRNode,
    LinkRecord,
    NodeKind,
    PageIR,
    PreservationState,
    Provenance,
    RegionRole,
)
from .serialize import MarkdownSerializer, SerializedPage
from .telemetry import MetricsRegistry, get_logger
from .urlkit import OutputPathMapper, ScopePolicy, canonicalize_url, page_id_for
from .validate import ValidationReport, Validator

__all__ = ["BuildResult", "Pipeline"]

_LOGGER = get_logger("pipeline")


@dataclass(slots=True)
class BuildResult:
    """Everything a completed build produced."""

    pages: list[PageIR] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    report: ValidationReport = field(default_factory=ValidationReport)
    metrics: dict[str, Any] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        """Return whether the build passed every mandatory gate."""
        return self.report.ok and not self.failures

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON build report."""
        return {
            "schema": "llmstxt-builder/build-report/1",
            "ok": self.ok,
            "builder_version": __version__,
            "generated_at": iso_now(),
            "duration_seconds": round(self.duration_seconds, 3),
            "page_count": len(self.pages),
            "artifacts": sorted(self.artifacts),
            "failures": list(self.failures),
            "validation": self.report.to_dict(),
            "metrics": self.metrics,
            "pages": [page.to_dict(include_nodes=False) for page in self.pages],
        }


@dataclass(slots=True)
class _WorkItem:
    """One frontier entry ordered by ``(depth, discovery_index)``."""

    depth: int
    index: int
    url: str

    def __lt__(self, other: _WorkItem) -> bool:
        return (self.depth, self.index) < (other.depth, other.index)


@dataclass(slots=True)
class _Sidecar:
    """On-disk compact PageIR used to reuse unchanged pages without reparsing."""

    directory: Path

    def path_for(self, page_id: str) -> Path:
        """Return the sidecar path for ``page_id``."""
        return self.directory / f"{page_id}.json"

    def load(self, page_id: str) -> dict[str, Any] | None:
        """Return the stored compact PageIR, or ``None``."""
        path = self.path_for(page_id)
        if not path.is_file():
            return None
        try:
            payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload

    def store(self, page: PageIR) -> None:
        """Persist the compact PageIR for a successfully published page."""
        try:
            atomic_write_text(
                self.path_for(page.page_id),
                json.dumps(page.to_dict(include_nodes=False), ensure_ascii=False, sort_keys=True),
            )
        except OSError as exc:  # pragma: no cover - disk pressure
            _LOGGER.warning("sidecar write failed for %s: %s", page.page_id, exc)


class Pipeline:
    """End-to-end build orchestrator."""

    def __init__(self, config: BuilderConfig, *, metrics: MetricsRegistry | None = None) -> None:
        self._config = config.validate()
        self._metrics = metrics or MetricsRegistry()
        self._fingerprint = config.fingerprint()
        self._mapper = OutputPathMapper(config.output, path_prefix=_local_path_prefix(config))
        self._graph = LinkGraph()
        self._validator = Validator(config)
        self._serializer = MarkdownSerializer(config)
        self._manifest = BuildManifest.load(config.root_path / config.output.manifest)
        self._sidecar = _Sidecar(Path(config.fetch.cache_dir) / "pages")
        self._lsh = LshIndex(max_distance=config.normalize.near_duplicate_distance)

        self._visited: set[str] = set()
        self._accepted = 0
        self._discovery_index = 0
        self._pages: dict[str, PageIR] = {}
        self._rendered: dict[str, SerializedPage] = {}
        self._reused_paths: set[str] = set()
        self._retained: set[str] = set()
        self._page_report = ValidationReport()
        self._failures: list[str] = []
        self._content_index: dict[str, str] = {}
        self._scope = ScopePolicy.from_seeds(config.scope, list(config.input.seeds))
        self._local_map: dict[str, Path] = {}

    # ------------------------------------------------------------------ #
    # Entry points
    # ------------------------------------------------------------------ #

    def run(self) -> BuildResult:
        """Run the complete build synchronously."""
        return asyncio.run(self.run_async())

    async def run_async(self) -> BuildResult:
        """Run phases P1-P9 and return the build result."""
        started = time.perf_counter()
        seeds = self._seed_urls()
        _LOGGER.info("starting build with %d seed(s)", len(seeds))

        async with Fetcher(self._config, self._metrics) as fetcher:
            fetcher.local_map = self._local_map
            await self._crawl(fetcher, seeds)

        result = self._finalize()
        result.duration_seconds = time.perf_counter() - started
        _LOGGER.info(
            "build finished: %d page(s), ok=%s, %.2fs",
            len(result.pages),
            result.ok,
            result.duration_seconds,
        )
        return result

    async def inspect(self, url: str) -> PageIR | None:
        """Fetch, parse and extract a single URL without publishing anything.

        Backs the ``inspect`` CLI subcommand, which is the primary tool for
        debugging extraction fidelity at node level (plan section 30).
        """
        if self._config.input.mode == "local":
            self._seed_urls()  # populates the public-URL to local-path map
        canonical = self._canonicalize(url)
        async with Fetcher(self._config, self._metrics) as fetcher:
            fetcher.local_map = self._local_map
            result = await fetcher.fetch(canonical)
        if not result.ok:
            return None
        return self._build_page(url, canonical, result)

    # ------------------------------------------------------------------ #
    # Phase P0/P1 -- seeds and crawl
    # ------------------------------------------------------------------ #

    def _seed_urls(self) -> list[str]:
        """Resolve the configured input mode into an ordered seed list."""
        source = self._config.input
        if source.mode == "local":
            local = LocalSource(
                root=Path(source.root_dir),
                include_globs=source.include_globs,
                base_url=source.base_url,
                exclude_dirs=source.exclude_dirs,
            )
            mapping = local.mapping()  # includes directory aliases for resolution
            seeds = local.urls()
            # Keys are canonicalized so the fetcher can be consulted with the
            # same identity the frontier uses.
            self._local_map = {
                self._canonicalize(url): path for url, path in mapping.items()
            }
            self._scope = ScopePolicy.from_seeds(self._config.scope, seeds)
            return seeds
        return list(source.seeds)

    async def _crawl(self, fetcher: Fetcher, seeds: list[str]) -> None:
        """Drain a bounded BFS frontier with a fixed worker pool."""
        queue: asyncio.PriorityQueue[_WorkItem] = asyncio.PriorityQueue()
        for url in seeds:
            self._enqueue(queue, url, depth=0)

        # Sized by the concurrency budget, never by the initial queue depth: a
        # recursive crawl from a single seed would otherwise run with exactly one
        # worker forever.  Idle workers simply await the queue.
        worker_count = max(1, self._config.fetch.concurrency)
        workers = [
            asyncio.create_task(self._worker(fetcher, queue), name=f"llmstxt-worker-{index}")
            for index in range(worker_count)
        ]
        try:
            await queue.join()
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    def _enqueue(self, queue: asyncio.PriorityQueue[_WorkItem], url: str, *, depth: int) -> bool:
        """Canonicalize, scope-check and enqueue one URL. Returns acceptance."""
        canonical = self._canonicalize(url)
        if not canonical or canonical in self._visited:
            return False
        if self._local_map and canonical not in self._local_map:
            # A local mirror is bounded by the tree on disk.  A link to a file
            # that is not there must not silently turn into a network request.
            _LOGGER.debug("outside the local tree, not enqueued: %s", canonical)
            return False
        decision = self._scope.accept(canonical, depth=depth, accepted_count=self._accepted)
        if not decision.accepted:
            _LOGGER.debug("scope rejected %s: %s", canonical, decision.reason)
            return False
        self._visited.add(canonical)
        self._accepted += 1
        self._discovery_index += 1
        self._metrics.increment("pages_discovered")
        queue.put_nowait(_WorkItem(depth=depth, index=self._discovery_index, url=canonical))
        return True

    async def _worker(self, fetcher: Fetcher, queue: asyncio.PriorityQueue[_WorkItem]) -> None:
        """Consume frontier items until cancelled."""
        while True:
            item = await queue.get()
            try:
                await self._process(fetcher, queue, item)
            except asyncio.CancelledError:  # pragma: no cover - shutdown path
                queue.task_done()
                raise
            except Exception as exc:  # a single bad page must not kill the build
                _LOGGER.exception("unhandled error processing %s", item.url)
                self._failures.append(f"{item.url}: {type(exc).__name__}: {exc}")
                self._metrics.increment("pages_failed")
                queue.task_done()
            else:
                queue.task_done()

    # ------------------------------------------------------------------ #
    # Phases P2-P5 -- per-page processing
    # ------------------------------------------------------------------ #

    async def _process(
        self, fetcher: Fetcher, queue: asyncio.PriorityQueue[_WorkItem], item: _WorkItem
    ) -> None:
        """Acquire, extract, serialize, validate and publish one page."""
        page_started = time.perf_counter()
        canonical = item.url

        if self._config.scope.obey_robots_txt and canonical.startswith(("http://", "https://")):
            await fetcher.load_robots(canonical)
            if not fetcher.robots.allowed(canonical):
                _LOGGER.info("robots.txt disallows %s", canonical)
                return

        entry = self._manifest.usable(canonical, self._fingerprint, __version__)
        with self._metrics.timer("fetch_latency"):
            result = await fetcher.fetch(
                canonical,
                etag=entry.etag if entry else "",
                last_modified=entry.last_modified if entry else "",
            )

        if not result.ok:
            self._metrics.increment("pages_failed")
            self._failures.append(f"{canonical}: {result.error or 'empty response'}")
            return
        self._metrics.increment("pages_fetched")

        if entry is not None and result.not_modified and self._reuse(entry, canonical, queue, item.depth):
            self._metrics.increment("pages_reused")
            return

        if not (result.is_html or result.is_markdown):
            _LOGGER.debug("skipping unsupported content type %s at %s", result.content_type, canonical)
            return

        page = self._build_page(canonical, canonical, result)
        if page is None:
            return

        # Everything that ends up inside the rendered document must be decided
        # *before* serialization; mutating the page afterwards would make the
        # published artifact differ from a replay of the same IR (INV-11).
        self._detect_duplicates(page)
        page.document_metadata.title = page.title
        if not page.document_metadata.description:
            page.document_metadata.description = _first_paragraph(page)

        with self._metrics.timer("serialize_latency"):
            rendered = self._serializer.render(page)

        report = self._validator.validate_page(page, rendered)
        if not report.ok:
            # INV-13: a page that fails validation is never published.
            self._failures.extend(report.failures)
            self._metrics.increment("pages_failed")
            return

        self._page_report.merge(report)
        self._register(page, rendered)
        self._publish_page(page, rendered)
        self._discover(queue, page, item.depth)
        self._release(page)
        self._metrics.observe("end_to_end_page_latency", (time.perf_counter() - page_started) * 1000.0)

    def _release(self, page: PageIR) -> None:
        """Drop the node tree after publication to bound resident memory.

        Everything downstream needs -- title, description, links, hashes,
        diagnostics -- has already been lifted into compact fields by the time
        this runs.  Without the release step the process would hold every page's
        full IR simultaneously, which is exactly the failure mode plan section 22
        forbids at 90K pages.
        """
        if page.page_id in self._retained:
            return
        page.root = IRNode(
            node_id=page.root.node_id,
            kind=NodeKind.DOCUMENT,
            tag_name="#document",
            source_order=0,
            source_xpath="",
            preservation_state=PreservationState.NORMALIZED,
        )

    def _build_page(self, source_uri: str, canonical: str, result: FetchResult) -> PageIR | None:
        """Phases P2-P4: parse, extract, normalise and hash one page."""
        page_id = page_id_for(canonical)
        base_uri = result.final_url or canonical
        markup, source_kind = result.text, "html"
        if result.is_markdown:
            # Markdown is rendered to HTML and then walked by the same extractor,
            # so a docs repository inherits every accounting and determinism
            # guarantee instead of needing a parallel implementation.
            rendered = load_markdown(result.text, title_fallback=_title_from_uri(canonical))
            markup, source_kind = rendered.html, f"markdown:{rendered.renderer}"
            self._metrics.increment("pages_from_markdown")
        try:
            with self._metrics.timer("parse_latency"):
                document, profile = parse_document(
                    markup, profile=self._config.extract.parser_profile
                )
            profile = f"{profile}+{source_kind}" if source_kind != "html" else profile
        except Exception as exc:
            self._failures.append(f"{canonical}: parse failed: {exc}")
            self._metrics.increment("pages_failed")
            return None

        with self._metrics.timer("extract_latency"):
            extraction = Extractor(self._config, page_id=page_id, base_uri=base_uri).run(document)

        # Reconcile the declared canonical link, if any and if still in scope.
        declared = extraction.document_metadata.canonical_link
        if declared:
            reconciled = self._canonicalize(declared)
            if reconciled and self._scope.accept(
                reconciled, depth=0, accepted_count=0
            ).accepted and reconciled != canonical:
                extraction.document_metadata.canonical_link = reconciled

        # Link identity is a pure function of the canonical target URI, so edges
        # can be resolved immediately instead of waiting for the whole crawl.
        # "internal" means "inside the configured crawl scope", which is a
        # page-local, deterministic fact (invariant INV-07).
        for link in extraction.links:
            if not link.resolved_uri:
                continue
            canonical_target = self._canonicalize(link.resolved_uri)
            if not canonical_target:
                continue
            link.is_internal = self._scope.accept(
                canonical_target, depth=0, accepted_count=0
            ).accepted
            if link.is_internal:
                link.target_page_id = page_id_for(canonical_target)

        page = PageIR(
            page_id=page_id,
            source_uri=source_uri,
            canonical_uri=canonical,
            fetch_metadata=FetchMetadata(
                source_uri=source_uri,
                final_uri=result.final_url,
                status_code=result.status,
                content_type=result.content_type,
                charset=result.encoding,
                tier=result.tier,
                from_cache=result.from_cache,
                byte_length=len(result.body),
                etag=result.etag,
                last_modified=result.last_modified,
                fetched_at=iso_now(),
                elapsed_ms=result.elapsed_ms,
                headers=result.headers,
            ),
            document_metadata=extraction.document_metadata,
            provenance=Provenance(
                builder_version=__version__,
                parser_profile=profile,
                config_fingerprint=self._fingerprint,
                ruleset_version=RULESET_VERSION,
                captured_at=iso_now(),
            ),
            root=extraction.root,
            outgoing_links=extraction.links,
            media=extraction.media,
            structured_data=extraction.structured_data,
            diagnostics=extraction.diagnostics,
            content_hash=extraction.content_hash,
            structure_hash=extraction.structure_hash,
            template_fingerprints=extraction.template_fingerprints,
            output_path=self._mapper.path_for(canonical),
        )
        self._metrics.increment("dom_nodes_captured", page.diagnostics.captured_content_nodes)
        self._metrics.increment("nodes_normalized", page.diagnostics.normalized_nodes)
        self._metrics.increment("nodes_media_referenced", page.diagnostics.media_referenced_nodes)
        self._metrics.increment("nodes_raw_preserved", page.diagnostics.raw_preserved_nodes)
        self._metrics.increment("nodes_rejected", page.diagnostics.rejected_nodes)
        self._metrics.increment("silent_drop_count", page.diagnostics.silent_drop_count)
        self._metrics.increment("links_discovered", len(page.outgoing_links))
        return page

    def _register(self, page: PageIR, rendered: SerializedPage) -> None:
        """Record a validated page in the graph, index and manifest."""
        self._pages[page.page_id] = page
        if len(self._retained) < max(1, self._config.validation.determinism_sample):
            # Retain a bounded sample intact so the determinism gate can replay
            # serialization without a second crawl.
            self._retained.add(page.page_id)
            self._rendered[page.page_id] = rendered
        self._graph.register_page(page)
        self._graph.add_edges(page.page_id, page.outgoing_links)
        self._manifest.record(
            ManifestEntry(
                canonical_uri=page.canonical_uri,
                page_id=page.page_id,
                output_path=page.output_path,
                content_hash=page.content_hash,
                structure_hash=page.structure_hash,
                outgoing_link_hash=stable_digest(
                    [link.resolved_uri for link in page.outgoing_links], length=16
                ),
                etag=page.fetch_metadata.etag,
                last_modified=page.fetch_metadata.last_modified,
                build_version=__version__,
                config_fingerprint=self._fingerprint,
                byte_length=rendered.byte_length,
                fetched_at=page.fetch_metadata.fetched_at,
            )
        )

    def _detect_duplicates(self, page: PageIR) -> None:
        """Stage exact and near-duplicate detection (plan section 14)."""
        owner = self._content_index.get(page.content_hash)
        if owner is not None and owner != page.canonical_uri:
            self._metrics.increment("duplicate_pages")
            page.diagnostics.warnings.append(f"exact duplicate of {owner}")
        else:
            self._content_index[page.content_hash] = page.canonical_uri

        if not self._config.normalize.near_duplicate_detection:
            return
        signature = simhash64(shingles(page.root.text_content()))
        candidates = self._lsh.candidates(signature, exclude=page.page_id)
        if candidates:
            self._metrics.increment("near_duplicate_candidates", len(candidates))
            page.diagnostics.warnings.append(
                "near-duplicate candidates: " + ", ".join(candidates[:5])
            )
        self._lsh.add(page.page_id, signature)

    def _publish_page(self, page: PageIR, rendered: SerializedPage) -> None:
        """Write one validated page atomically (plan section 19)."""
        target = self._config.docs_path / page.output_path
        atomic_write_text(target, rendered.markdown)
        self._sidecar.store(page)
        self._metrics.increment("markdown_bytes_written", rendered.byte_length)

    def _reuse(
        self,
        entry: ManifestEntry,
        canonical: str,
        queue: asyncio.PriorityQueue[_WorkItem],
        depth: int,
    ) -> bool:
        """Reuse the previous artifact for an unchanged page (INV-12).

        Requires all three of: an intact output file, a readable sidecar, and a
        matching configuration fingerprint.  If any is missing the caller falls
        through to a full reprocess rather than publishing a stale document.
        """
        output = self._config.docs_path / entry.output_path
        if not output.is_file():
            return False
        payload = self._sidecar.load(entry.page_id)
        if payload is None:
            return False
        self._graph.page_ids[canonical] = entry.page_id
        self._graph.canonical_uris[entry.page_id] = canonical
        self._graph.output_paths[entry.page_id] = entry.output_path
        self._graph.titles[entry.page_id] = str(payload.get("document_metadata", {}).get("title", ""))
        edges = [
            LinkRecord(
                source_page_id=entry.page_id,
                target_uri=str(raw.get("target_uri", "")),
                resolved_uri=str(raw.get("resolved_uri", "")),
                anchor_text=str(raw.get("anchor_text", "")),
                rel=str(raw.get("rel", "")),
                source_region=RegionRole(raw.get("source_region", "unspecified")),
                source_xpath=str(raw.get("source_xpath", "")),
                target_page_id=str(raw.get("target_page_id", "")),
                is_internal=bool(raw.get("is_internal", False)),
            )
            for raw in payload.get("outgoing_links", [])
        ]
        self._graph.add_edges(entry.page_id, edges)
        self._reused_paths.add(entry.output_path)
        self._pages[entry.page_id] = self._page_from_sidecar(entry, canonical, payload, edges)
        self._manifest.record(entry)
        if self._config.input.recursive:
            for link in edges:
                if link.resolved_uri:
                    self._enqueue(queue, link.resolved_uri, depth=depth + 1)
        return True

    def _page_from_sidecar(
        self,
        entry: ManifestEntry,
        canonical: str,
        payload: dict[str, Any],
        edges: list[LinkRecord],
    ) -> PageIR:
        """Rebuild the compact PageIR of a reused page for indexing purposes.

        The node tree is intentionally empty: a reused page is republished from
        its existing artifact, so only the facts the index and the link map need
        are restored.
        """
        metadata = payload.get("document_metadata", {})
        document_metadata = DocumentMetadata(
            title=str(metadata.get("title", "")),
            description=str(metadata.get("description", "")),
            lang=str(metadata.get("lang", "")),
            canonical_link=str(metadata.get("canonical_link", "")),
        )
        return PageIR(
            page_id=entry.page_id,
            source_uri=canonical,
            canonical_uri=canonical,
            fetch_metadata=FetchMetadata(source_uri=canonical, tier="reused", from_cache=True),
            document_metadata=document_metadata,
            provenance=Provenance(
                builder_version=entry.build_version or __version__,
                parser_profile="reused",
                config_fingerprint=entry.config_fingerprint,
                ruleset_version=RULESET_VERSION,
            ),
            root=IRNode(
                node_id="n000000",
                kind=NodeKind.DOCUMENT,
                tag_name="#document",
                source_order=0,
                source_xpath="",
                preservation_state=PreservationState.NORMALIZED,
            ),
            outgoing_links=edges,
            content_hash=entry.content_hash,
            structure_hash=entry.structure_hash,
            output_path=entry.output_path,
        )

    def _discover(self, queue: asyncio.PriorityQueue[_WorkItem], page: PageIR, depth: int) -> None:
        """Enqueue newly discovered, in-scope link targets (recursive mode only)."""
        if not self._config.input.recursive:
            return
        for link in page.outgoing_links:
            if link.resolved_uri:
                self._enqueue(queue, link.resolved_uri, depth=depth + 1)

    # ------------------------------------------------------------------ #
    # Phases P6-P9 -- maps, index, gates, publication
    # ------------------------------------------------------------------ #

    def _finalize(self) -> BuildResult:
        """Build the link map, ``llms.txt``, run build gates and publish."""
        pages = sorted(self._pages.values(), key=lambda page: page.canonical_uri)
        result = BuildResult(pages=pages, failures=list(self._failures))

        self._graph.finalize()
        self._metrics.increment(
            "unique_links", len({link.resolved_uri for page in pages for link in page.outgoing_links})
        )

        report = ValidationReport()
        report.merge(self._page_report)
        report.merge(self._validator.validate_paths(pages))
        published = {page.output_path for page in pages} | self._reused_paths
        report.merge(self._validator.validate_links(self._graph, published))
        report.merge(self._validator.validate_determinism(pages, self._rendered))
        dangling = self._graph.dangling_links()
        if dangling:
            report.warn(f"{dangling} in-scope link(s) point to pages outside this build's bounds")

        artifacts = [str(Path(self._config.output.docs_dir) / page.output_path) for page in pages]

        index_files = LlmsTxtBuilder(self._config, self._graph).build(pages)
        for relative, content in sorted(index_files.items()):
            report.merge(self._validator.validate_llms_txt(relative, content))
            atomic_write_text(self._config.root_path / relative, content)
            artifacts.append(relative)

        link_map_path = self._config.root_path / self._config.output.link_map
        atomic_write_text(link_map_path, self._graph.to_json())
        artifacts.append(self._config.output.link_map)

        self._manifest.build_version = __version__
        self._manifest.config_fingerprint = self._fingerprint
        self._manifest.prune({page.canonical_uri for page in pages})
        self._manifest.save(self._config.root_path / self._config.output.manifest)

        result.report = report
        result.artifacts = artifacts
        result.metrics = self._metrics.snapshot()

        report_path = self._config.root_path / self._config.output.report
        atomic_write_text(
            report_path, json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )
        return result

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _canonicalize(self, url: str) -> str:
        """Canonicalize ``url`` under the configured normalisation policy."""
        return canonicalize_url(url, self._config.normalize)


def _title_from_uri(canonical: str) -> str:
    """Derive a readable fallback title from the last path segment."""
    segment = urlsplit(canonical).path.rstrip("/").rsplit("/", 1)[-1]
    stem = segment.rsplit(".", 1)[0]
    words = [word for word in stem.replace("_", "-").split("-") if word and not word.isdigit()]
    return " ".join(word[:1].upper() + word[1:] for word in words)


def _local_path_prefix(config: BuilderConfig) -> str:
    """Return the URI path prefix to strip when mirroring a local site tree.

    Without this the artifact tree would embed the builder's absolute filesystem
    layout (``docs/C-/Users/.../site/api/index.md``), which is neither portable
    nor reviewable.
    """
    if config.input.mode != "local":
        return ""
    if config.input.base_url:
        # The base URL may itself sit under a path (a GitHub Pages project site,
        # a docs subdirectory).  That prefix is shared by every page, so keeping
        # it would add a constant, meaningless level to the whole mirror.
        prefix = urlsplit(config.input.base_url).path
        return "" if prefix in {"", "/"} else (prefix if prefix.endswith("/") else f"{prefix}/")
    root = Path(config.input.root_dir).resolve()
    prefix = urlsplit(root.as_uri()).path
    return prefix if prefix.endswith("/") else f"{prefix}/"


def _first_paragraph(page: PageIR, *, limit: int = 200) -> str:
    """Return the first substantial paragraph of a page, for index descriptions."""
    for node in page.root.walk():
        if node.kind is NodeKind.PARAGRAPH:
            text = " ".join(node.text_content().split())
            if len(text) >= 40:
                return text if len(text) <= limit else f"{text[:limit].rsplit(' ', 1)[0]}…"
    return ""


def build(config: BuilderConfig) -> BuildResult:
    """Run a full build and raise on gate failure.

    Convenience entry point for CI: the exception carries every failure message,
    which is what a build log needs (plan section 24).
    """
    result = Pipeline(config).run()
    if not result.ok:
        raise ValidationGateError(
            "build validation failed",
            failures=[*result.report.failures, *result.failures],
        )
    return result
