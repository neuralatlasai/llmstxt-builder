"""Tests for Markdown source ingestion.

Markdown is rendered to HTML and walked by the *same* extractor as crawled pages,
so these tests assert two things: the conversion itself, and that a Markdown
corpus inherits the accounting, determinism and indexing guarantees unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from llmstxt_builder.config import BuilderConfig
from llmstxt_builder.markdown_source import (
    MARKDOWN_EXTENSIONS,
    is_markdown_path,
    load_markdown,
)
from llmstxt_builder.pipeline import Pipeline

SAMPLE = """---
title: Objective Contract
description: A falsifiable contract between purpose and constraints.
tags: [architecture, slo]
---

# Objective Contract

An objective is **falsifiable** or it is a *hope*. See [the guide](./guide.md).

## Budget

| Stage | Budget |
| --- | --- |
| Perception | 12 ms |

```python
def budget() -> int:
    return 12
```

- first
- second
  1. nested

> Determinism is a feature.

![Diagram](images/contract.webp)
"""


class TestFrontMatter:
    """Front matter is metadata, not page content."""

    def test_declared_title_and_description_reach_the_head(self) -> None:
        document = load_markdown(SAMPLE)
        assert document.title == "Objective Contract"
        assert document.description.startswith("A falsifiable contract")
        assert "<title>Objective Contract</title>" in document.html

    def test_extra_front_matter_keys_are_preserved_as_meta(self) -> None:
        document = load_markdown(SAMPLE)
        assert "tags" in document.front_matter
        assert 'name="tags"' in document.html

    def test_front_matter_is_not_rendered_as_body_content(self) -> None:
        assert "---" not in load_markdown(SAMPLE).html.split("<body>")[1]

    def test_document_without_front_matter(self) -> None:
        document = load_markdown("# Plain\n\nBody text.\n")
        assert document.front_matter == {}
        assert document.title == "Plain"

    def test_title_falls_back_to_the_first_heading_then_the_caller(self) -> None:
        assert load_markdown("# From Heading\n").title == "From Heading"
        assert load_markdown("no heading here", title_fallback="Derived Name").title == "Derived Name"
        assert load_markdown("no heading here").title == ""


class TestRendering:
    """Block and inline constructs survive the conversion."""

    @pytest.mark.parametrize(
        ("needle", "why"),
        [
            ("<h1>", "heading"),
            ("<h2>", "sub-heading"),
            ("<strong>", "strong emphasis"),
            ("<em>", "emphasis"),
            ("<table>", "pipe table"),
            ("<code", "fenced code"),
            ("<ul>", "unordered list"),
            ("<ol>", "ordered list"),
            ("<blockquote>", "block quote"),
            ("<img", "image"),
            ("<a href", "link"),
        ],
    )
    def test_construct_is_rendered(self, needle: str, why: str) -> None:
        assert needle in load_markdown(SAMPLE).html, f"{why} was lost in conversion"

    def test_a_renderer_is_always_reported(self) -> None:
        assert load_markdown(SAMPLE).renderer

    def test_builtin_fallback_covers_the_block_constructs(self) -> None:
        """The dependency-free path must work when no renderer is installed."""
        from llmstxt_builder.markdown_source import _render_builtin

        html = _render_builtin(SAMPLE.split("---", 2)[-1])
        for needle in ("<h1>", "<h2>", "<table>", "<pre><code", "<ul>", "<blockquote>", "<img"):
            assert needle in html


@pytest.mark.parametrize("extension", sorted(MARKDOWN_EXTENSIONS))
def test_markdown_extensions_are_recognised(extension: str) -> None:
    assert is_markdown_path(f"doc{extension}")
    assert is_markdown_path(f"DOC{extension.upper()}")


def test_html_is_not_treated_as_markdown() -> None:
    assert not is_markdown_path("page.html")


@pytest.fixture
def docs_repo(tmp_path: Path) -> Path:
    """A miniature documentation repository, including a directory to exclude."""
    root = tmp_path / "repo"
    (root / "chapters" / "01-intro").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config.md").write_text("# Should never be ingested\n", encoding="utf-8")
    (root / "README.md").write_text(
        "# Handbook\n\nEntry point for the generated corpus, long enough to describe.\n\n"
        "See [chapter one](chapters/01-intro/01-start.md).\n",
        encoding="utf-8",
    )
    (root / "chapters" / "01-intro" / "01-start.md").write_text(SAMPLE, encoding="utf-8")
    (root / "chapters" / "01-intro" / "02-next.md").write_text(
        "# Next Steps\n\nFollow-on material with enough prose to form a description.\n\n"
        "Back to [the handbook](../../README.md).\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def repo_config(tmp_path: Path, docs_repo: Path) -> BuilderConfig:
    """Configuration mirroring the miniature repository under a public origin."""
    return BuilderConfig.from_mapping(
        {
            "input": {
                "mode": "local",
                "root_dir": str(docs_repo),
                "base_url": "https://docs.example/book/",
                "include_globs": ["**/*.md"],
                "recursive": True,
            },
            "scope": {"allowed_hosts": ["docs.example"], "obey_robots_txt": False},
            "output": {"root": str(tmp_path / "dist")},
            "fetch": {"cache_dir": str(tmp_path / "cache")},
        }
    ).validate()


class TestMarkdownRepositoryBuild:
    """A docs repository is a first-class input mode, not a special case."""

    def test_all_markdown_pages_are_published(self, repo_config: BuilderConfig) -> None:
        result = Pipeline(repo_config).run()
        assert result.ok, result.report.failures + result.failures
        assert len(result.pages) == 3

    def test_excluded_directories_are_never_ingested(self, repo_config: BuilderConfig) -> None:
        result = Pipeline(repo_config).run()
        assert all(".git" not in page.canonical_uri for page in result.pages)

    def test_accounting_holds_for_markdown_sources(self, repo_config: BuilderConfig) -> None:
        result = Pipeline(repo_config).run()
        assert result.metrics["counters"]["silent_drop_count"] == 0
        assert result.metrics["counters"]["pages_from_markdown"] == 3

    def test_base_url_path_prefix_is_stripped_from_the_mirror(
        self, repo_config: BuilderConfig
    ) -> None:
        """``/book/`` is shared by every page and must not appear in every path."""
        result = Pipeline(repo_config).run()
        paths = {page.output_path for page in result.pages}
        assert "index.md" in paths
        assert "chapters/01-intro/01-start/index.md" in paths
        assert not any(path.startswith("book/") for path in paths)

    def test_relative_links_between_documents_resolve(self, repo_config: BuilderConfig) -> None:
        result = Pipeline(repo_config).run()
        readme = next(page for page in result.pages if page.output_path == "index.md")
        targets = {link.resolved_uri for link in readme.outgoing_links}
        assert "https://docs.example/book/chapters/01-intro/01-start.md" in targets
        assert all(link.is_internal for link in readme.outgoing_links)

    def test_front_matter_description_reaches_the_index(self, repo_config: BuilderConfig) -> None:
        Pipeline(repo_config).run()
        content = (repo_config.root_path / "llms.txt").read_text(encoding="utf-8")
        assert "falsifiable contract" in content

    def test_provenance_records_the_markdown_renderer(self, repo_config: BuilderConfig) -> None:
        result = Pipeline(repo_config).run()
        assert all(page.provenance.parser_profile.startswith("stdlib+markdown:") for page in result.pages)

    def test_rebuild_is_deterministic_and_incremental(self, repo_config: BuilderConfig) -> None:
        Pipeline(repo_config).run()
        before = _bodies(repo_config)
        second = Pipeline(repo_config).run()
        assert second.ok
        assert second.metrics["counters"]["pages_reused"] == 3
        assert _bodies(repo_config) == before


def _bodies(config: BuilderConfig) -> dict[str, str]:
    """Artifact contents with the documented volatile field removed."""
    return {
        str(path.relative_to(config.docs_path)): "\n".join(
            line
            for line in path.read_text(encoding="utf-8").split("\n")
            if not line.startswith(("captured_at:", "fetched_at:"))
        )
        for path in sorted(config.docs_path.rglob("*.md"))
    }
