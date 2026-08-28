"""End-to-end tests: build, index generation, gates, incremental reuse, adapter."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from llmstxt_builder.agent import DocumentAdapter, parse_front_matter
from llmstxt_builder.config import BuilderConfig, load_config
from llmstxt_builder.errors import ConfigurationError, ValidationGateError
from llmstxt_builder.hashing import LshIndex, hamming_distance, shingles, simhash64
from llmstxt_builder.manifest import BuildManifest, ManifestEntry, atomic_write_text
from llmstxt_builder.pipeline import Pipeline, build
from llmstxt_builder.serialize import MarkdownSerializer
from llmstxt_builder.telemetry import MetricsRegistry

#: Every ``llms.txt`` list item must carry a Markdown hyperlink.
_LINK_ITEM = re.compile(r"^-\s+\[[^\]]+\]\([^)]+\)")


@pytest.fixture
def built(local_config: BuilderConfig):
    """A completed build of the local fixture site."""
    return Pipeline(local_config).run(), local_config


class TestEndToEndBuild:
    """Plan section 34: the POC acceptance criteria, as executable checks."""

    def test_build_passes_every_gate(self, built) -> None:
        result, _ = built
        assert result.ok, result.report.failures + result.failures
        assert len(result.pages) == 3

    def test_every_page_produces_markdown_in_the_mirror(self, built) -> None:
        result, config = built
        for page in result.pages:
            artifact = config.docs_path / page.output_path
            assert artifact.is_file()
            assert artifact.read_text(encoding="utf-8").startswith("---\n")

    def test_docs_tree_mirrors_the_url_path_policy(self, built) -> None:
        _, config = built
        assert (config.docs_path / "index.md").is_file()
        assert (config.docs_path / "docs" / "guide" / "index.md").is_file()

    def test_silent_drop_count_is_zero(self, built) -> None:
        result, _ = built
        assert result.metrics["counters"]["silent_drop_count"] == 0
        assert all(page.diagnostics.silent_drop_count == 0 for page in result.pages)

    def test_llms_txt_structure(self, built) -> None:
        result, config = built
        content = (config.root_path / "llms.txt").read_text(encoding="utf-8")
        lines = [line for line in content.split("\n") if line.strip()]
        assert lines[0].startswith("# ")
        assert lines[1].startswith("> ")
        assert any(line.startswith("## ") for line in lines)
        assert "docs/index.md" in content

    def test_optional_material_is_sectioned_separately(self, built) -> None:
        _, config = built
        content = (config.root_path / "llms.txt").read_text(encoding="utf-8")
        optional = content.split("## Optional")[-1]
        assert "legal" in optional

    def test_link_map_is_an_adjacency_list_with_degrees(self, built) -> None:
        _, config = built
        payload = json.loads((config.root_path / "link-map.json").read_text(encoding="utf-8"))
        assert payload["vertex_count"] == 3
        assert payload["edge_count"] >= 2
        assert isinstance(payload["adjacency"], dict)
        home = next(page for page in payload["pages"] if page["title"] == "Home")
        assert home["in_degree"] >= 1

    def test_build_report_is_written(self, built) -> None:
        _, config = built
        report = json.loads((config.root_path / "build-report.json").read_text(encoding="utf-8"))
        assert report["ok"] is True
        assert report["metrics"]["counters"]["pages_fetched"] == 3

    def test_recursive_discovery_follows_in_scope_links(self, built) -> None:
        result, _ = built
        assert {page.title for page in result.pages} == {"Home", "Guide", "Legal"}


class TestDeterminismAndIncremental:
    """Invariants INV-11 and INV-12."""

    def test_second_build_is_content_identical(self, local_config: BuilderConfig) -> None:
        first = Pipeline(local_config).run()
        bodies_first = _artifact_bodies(local_config)
        second = Pipeline(local_config).run()
        assert second.ok
        assert bodies_first == _artifact_bodies(local_config)
        assert {p.content_hash for p in first.pages} == {p.content_hash for p in second.pages}

    def test_unchanged_pages_are_reused_not_reprocessed(self, local_config: BuilderConfig) -> None:
        Pipeline(local_config).run()
        second = Pipeline(local_config).run()
        assert second.metrics["counters"]["pages_reused"] == 3
        assert second.metrics["counters"]["dom_nodes_captured"] == 0
        assert len(second.pages) == 3

    def test_changed_page_is_reprocessed(self, local_config: BuilderConfig, site_tree: Path) -> None:
        Pipeline(local_config).run()
        guide = site_tree / "docs" / "guide.html"
        guide.write_text(
            guide.read_text(encoding="utf-8").replace("Guide body", "Rewritten body"), encoding="utf-8"
        )
        second = Pipeline(local_config).run()
        assert second.metrics["counters"]["pages_reused"] < 3
        artifact = (local_config.docs_path / "docs" / "guide" / "index.md").read_text(encoding="utf-8")
        assert "Rewritten body" in artifact

    def test_configuration_change_invalidates_reuse(self, local_config: BuilderConfig) -> None:
        Pipeline(local_config).run()
        changed = BuilderConfig.from_mapping(
            {**local_config.to_dict(), "output": {**local_config.to_dict()["output"],
                                                  "include_diagnostics": False}}
        )
        second = Pipeline(changed).run()
        assert second.metrics["counters"]["pages_reused"] == 0


class TestGates:
    """Plan section 24: failures block publication."""

    def test_build_helper_raises_on_gate_failure(self, tmp_path: Path) -> None:
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "urls", "seeds": ["https://unresolvable.invalid/x"]},
                "output": {"root": str(tmp_path / "dist")},
                "fetch": {"cache_dir": str(tmp_path / "cache"), "max_retries": 0, "timeout_seconds": 2},
                "scope": {"obey_robots_txt": False},
            }
        )
        with pytest.raises(ValidationGateError) as excinfo:
            build(config)
        assert excinfo.value.failures

    def test_failed_page_is_not_published(self, tmp_path: Path) -> None:
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "urls", "seeds": ["https://unresolvable.invalid/x"]},
                "output": {"root": str(tmp_path / "dist")},
                "fetch": {"cache_dir": str(tmp_path / "cache"), "max_retries": 0, "timeout_seconds": 2},
                "scope": {"obey_robots_txt": False},
            }
        )
        result = Pipeline(config).run()
        assert not result.ok
        assert not list((tmp_path / "dist" / "docs").rglob("*.md"))


class TestManifest:
    """Persistent incremental state and failure-safe publication."""

    def test_round_trip(self, tmp_path: Path) -> None:
        manifest = BuildManifest(build_version="1.0.0", config_fingerprint="abc")
        manifest.record(ManifestEntry(canonical_uri="https://e.example/", page_id="p", output_path="i.md"))
        path = tmp_path / "m.json"
        manifest.save(path)
        assert BuildManifest.load(path).get("https://e.example/") is not None

    def test_corrupt_manifest_degrades_to_full_rebuild(self, tmp_path: Path) -> None:
        path = tmp_path / "m.json"
        path.write_text("{not json", encoding="utf-8")
        assert BuildManifest.load(path).entries == {}

    def test_entry_is_unusable_after_a_version_change(self) -> None:
        manifest = BuildManifest()
        manifest.record(
            ManifestEntry(
                canonical_uri="https://e.example/",
                page_id="p",
                output_path="i.md",
                build_version="1.0.0",
                config_fingerprint="abc",
            )
        )
        assert manifest.usable("https://e.example/", "abc", "1.0.0") is not None
        assert manifest.usable("https://e.example/", "changed", "1.0.0") is None
        assert manifest.usable("https://e.example/", "abc", "2.0.0") is None

    def test_atomic_write_normalises_newlines(self, tmp_path: Path) -> None:
        target = tmp_path / "a" / "b.txt"
        atomic_write_text(target, "one\r\ntwo\n")
        assert target.read_bytes() == b"one\ntwo\n"

    def test_atomic_write_leaves_no_temporary_files(self, tmp_path: Path) -> None:
        atomic_write_text(tmp_path / "x.md", "content")
        assert [p.name for p in tmp_path.iterdir()] == ["x.md"]


class TestDuplicateDetection:
    """Plan section 14: staged detection, never all-pairs."""

    def test_identical_text_has_identical_signature(self) -> None:
        text = "the quick brown fox jumps over the lazy dog again and again"
        assert simhash64(shingles(text)) == simhash64(shingles(text))

    def test_near_duplicates_are_close_and_different_texts_are_far(self) -> None:
        base = "the quick brown fox jumps over the lazy dog " * 4
        near = base.replace("lazy dog", "lazy cat", 1)
        far = "completely unrelated prose about distributed systems and storage " * 4
        assert hamming_distance(simhash64(shingles(base)), simhash64(shingles(near))) <= 6
        assert hamming_distance(simhash64(shingles(base)), simhash64(shingles(far))) > 6

    def test_lsh_index_returns_only_near_candidates(self) -> None:
        index = LshIndex(max_distance=3)
        base = simhash64(shingles("alpha beta gamma delta epsilon zeta eta theta " * 3))
        index.add("a", base)
        index.add("b", simhash64(shingles("totally different words here for contrast " * 3)))
        assert index.candidates(base, exclude="") == ["a"]

    def test_duplicate_pages_are_flagged_in_diagnostics(self, tmp_path: Path, site_tree: Path) -> None:
        (site_tree / "copy.html").write_text(
            (site_tree / "index.html").read_text(encoding="utf-8"), encoding="utf-8"
        )
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "local", "root_dir": str(site_tree),
                          "base_url": "https://fixture.example/"},
                "scope": {"obey_robots_txt": False},
                "output": {"root": str(tmp_path / "dist")},
                "fetch": {"cache_dir": str(tmp_path / "cache")},
            }
        )
        result = Pipeline(config).run()
        assert result.metrics["counters"]["duplicate_pages"] >= 1
        assert any(
            any("duplicate" in warning for warning in page.diagnostics.warnings)
            for page in result.pages
        )


class TestIndexCompleteness:
    """The index is a navigation layer; omitting pages from it is a loss too."""

    def test_every_page_is_reachable_from_the_index(self, built) -> None:
        result, config = built
        content = (config.root_path / "llms.txt").read_text(encoding="utf-8")
        for page in result.pages:
            assert page.output_path in content, f"{page.canonical_uri} missing from llms.txt"

    def test_every_list_item_carries_a_hyperlink(self, built) -> None:
        """The format requires ``[name](url)`` on every list item."""
        _, config = built
        for path in config.root_path.rglob("llms.txt"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if line.startswith("- "):
                    assert _LINK_ITEM.match(line), f"{path.name}:{number}: {line!r}"

    def test_a_small_link_budget_never_drops_pages(self, local_config: BuilderConfig) -> None:
        """With no spillable prefix, a tight budget must list everything anyway."""
        tightened = BuilderConfig.from_mapping(
            {
                **local_config.to_dict(),
                "output": {**local_config.to_dict()["output"], "max_links_per_section": 1},
            }
        )
        result = Pipeline(tightened).run()
        content = (tightened.root_path / "llms.txt").read_text(encoding="utf-8")
        assert result.ok
        for page in result.pages:
            assert page.output_path in content


class TestDeterminismGateIsNotVacuous:
    """A gate that silently checks nothing is worse than no gate."""

    def test_gate_actually_performs_comparisons(self, built) -> None:
        result, _ = built
        assert result.report.checks.get("determinism", 0) >= 1

    def test_gate_warns_when_it_can_compare_nothing(self, config: BuilderConfig) -> None:
        from llmstxt_builder.validate import Validator

        report = Validator(config).validate_determinism([], {})
        assert report.ok
        assert any("no comparisons" in warning for warning in report.warnings)

    def test_gate_detects_a_divergent_replay(self, built) -> None:
        """Mutating a retained page after rendering must be caught."""
        from llmstxt_builder.validate import Validator

        result, config = built
        page = result.pages[0]
        rendered = MarkdownSerializer(config).render(page)
        page.document_metadata.title = f"{page.document_metadata.title} (injected after rendering)"
        report = Validator(config).validate_determinism([page], {page.page_id: rendered})
        assert not report.ok


class TestAgentAdapter:
    """Plan section 25: two-stage navigation over the published corpus."""

    def test_navigate_ranks_index_entries(self, built) -> None:
        _, config = built
        adapter = DocumentAdapter(root=config.root_path)
        results = adapter.navigate("guide deployment", limit=3)
        assert results
        assert "guide" in results[0].url.lower()

    def test_documents_are_split_by_region_with_provenance(self, built) -> None:
        _, config = built
        documents = list(DocumentAdapter(root=config.root_path).documents())
        assert documents
        assert all(doc.metadata["page_id"] for doc in documents)
        roles = {doc.metadata["region_role"] for doc in documents}
        assert "main" in roles

    def test_region_weighting_prefers_main_over_navigation(self, built) -> None:
        _, config = built
        documents = list(DocumentAdapter(root=config.root_path).documents())
        main = next(doc for doc in documents if doc.metadata["region_role"] == "main")
        nav = next(
            (doc for doc in documents if doc.metadata["region_role"] == "navigation"), None
        )
        if nav is not None:
            assert main.weight > nav.weight

    def test_whole_page_mode(self, built) -> None:
        _, config = built
        documents = list(DocumentAdapter(root=config.root_path).documents(by_region=False))
        assert len(documents) == 3

    def test_front_matter_round_trip(self) -> None:
        fields, body = parse_front_matter('---\ntitle: "A \\"quoted\\" title"\n---\n\nBody\n')
        assert fields["title"] == 'A "quoted" title'
        assert body.strip() == "Body"


class TestConfiguration:
    """The configuration contract fails loudly rather than silently."""

    def test_unknown_key_is_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="unknown configuration key"):
            BuilderConfig.from_mapping({"scope": {"max_pagez": 10}})

    def test_contradictory_concurrency_is_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="per_host_concurrency"):
            BuilderConfig.from_mapping(
                {"input": {"mode": "urls", "seeds": ["https://e.example/"]},
                 "fetch": {"concurrency": 2, "per_host_concurrency": 8}}
            ).validate()

    def test_missing_seeds_is_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="seeds"):
            BuilderConfig.from_mapping({"input": {"mode": "urls"}}).validate()

    def test_fingerprint_ignores_observability_only(self) -> None:
        base = {"input": {"mode": "urls", "seeds": ["https://e.example/"]}}
        quiet = BuilderConfig.from_mapping({**base, "observability": {"log_level": "ERROR"}})
        loud = BuilderConfig.from_mapping({**base, "observability": {"log_level": "DEBUG"}})
        other = BuilderConfig.from_mapping({**base, "output": {"docs_dir": "pages"}})
        assert quiet.fingerprint() == loud.fingerprint()
        assert quiet.fingerprint() != other.fingerprint()

    def test_yaml_file_loading(self, tmp_path: Path) -> None:
        path = tmp_path / "c.yaml"
        path.write_text(
            "input:\n  mode: urls\n  seeds: ['https://e.example/']\nscope:\n  max_pages: 5\n",
            encoding="utf-8",
        )
        config = load_config(path)
        assert config.scope.max_pages == 5
        assert config.input.seeds == ("https://e.example/",)

    def test_overrides_are_merged_over_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "c.yaml"
        path.write_text("input:\n  mode: urls\n  seeds: ['https://e.example/']\n", encoding="utf-8")
        config = load_config(path, overrides={"scope": {"max_pages": 7}})
        assert config.scope.max_pages == 7


def test_metrics_registry_reports_the_documented_surface() -> None:
    """Plan section 32: every named counter exists, latencies summarise."""
    registry = MetricsRegistry()
    registry.increment("pages_fetched", 3)
    registry.observe("fetch_latency", 10.0)
    registry.observe("fetch_latency", 30.0)
    snapshot = registry.snapshot()
    assert snapshot["counters"]["pages_fetched"] == 3
    assert snapshot["counters"]["silent_drop_count"] == 0
    assert snapshot["latencies"]["fetch_latency"]["count"] == 2
    assert snapshot["latencies"]["fetch_latency"]["max_ms"] == 30.0


def _artifact_bodies(config: BuilderConfig) -> dict[str, str]:
    """Return artifact contents with volatile fields removed."""
    volatile = ("captured_at:", "fetched_at:")
    bodies: dict[str, str] = {}
    for path in sorted(config.docs_path.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        bodies[str(path.relative_to(config.docs_path))] = "\n".join(
            line for line in text.split("\n") if not line.startswith(volatile)
        )
    return bodies
