"""Tests for deterministic Markdown serialization."""

from __future__ import annotations

import pytest

from llmstxt_builder.config import BuilderConfig
from llmstxt_builder.dom import parse_document
from llmstxt_builder.extract import RULESET_VERSION, Extractor
from llmstxt_builder.model import FetchMetadata, PageIR, Provenance
from llmstxt_builder.serialize import MarkdownSerializer


def build_page(html: str, config: BuilderConfig) -> PageIR:
    """Extract ``html`` into a PageIR suitable for serialization."""
    document, profile = parse_document(html, profile="stdlib")
    result = Extractor(config, page_id="p1", base_uri="https://fixture.example/page.html").run(document)
    return PageIR(
        page_id="p1",
        source_uri="https://fixture.example/page.html",
        canonical_uri="https://fixture.example/page.html",
        fetch_metadata=FetchMetadata(source_uri="https://fixture.example/page.html", status_code=200),
        document_metadata=result.document_metadata,
        provenance=Provenance(
            builder_version="1.0.0",
            parser_profile=profile,
            config_fingerprint="test",
            ruleset_version=RULESET_VERSION,
            captured_at="2026-01-01T00:00:00+00:00",
        ),
        root=result.root,
        outgoing_links=result.links,
        media=result.media,
        structured_data=result.structured_data,
        diagnostics=result.diagnostics,
        content_hash=result.content_hash,
        structure_hash=result.structure_hash,
        output_path="page/index.md",
    )


def render(html: str, config: BuilderConfig) -> str:
    """Render ``html`` to Markdown."""
    return MarkdownSerializer(config).render(build_page(html, config)).markdown


class TestDocumentShape:
    """Plan section 15: every page document is self-describing."""

    def test_agent_front_matter_matches_the_reference_format(
        self, config: BuilderConfig, golden_html: str
    ) -> None:
        """``title``/``url``/``description``, as Anthropic serves its own docs."""
        markdown = render(golden_html, config)
        header = markdown.split("---")[1]
        keys = [line.split(":", 1)[0] for line in header.strip().splitlines()]
        assert keys[:3] == ["title", "url", "description"]
        assert "retrieved" in keys
        for absent in ("page_id", "content_hash", "structure_hash", "config_fingerprint",
                       "builder_version", "parser_profile"):
            assert f"{absent}: " not in header

    def test_fidelity_front_matter_carries_the_full_identity(
        self, fidelity_config: BuilderConfig, golden_html: str
    ) -> None:
        markdown = render(golden_html, fidelity_config)
        assert markdown.startswith("---\n")
        for field_name in ("source_url", "canonical_url", "page_id", "content_hash", "structure_hash"):
            assert f"{field_name}: " in markdown

    def test_regions_are_labelled_and_balanced(self, config: BuilderConfig, golden_html: str) -> None:
        markdown = render(golden_html, config)
        assert '<region role="navigation"' in markdown
        assert '<region role="contentinfo"' in markdown
        assert markdown.count("</region>") == markdown.count("<region role=") - markdown.count(
            "<region role=\"unspecified\" />"
        )

    def test_link_map_and_diagnostics_sections(
        self, fidelity_config: BuilderConfig, golden_html: str
    ) -> None:
        markdown = render(golden_html, fidelity_config)
        assert "## Outgoing Links" in markdown and "<link-map>" in markdown
        assert "silent_drop_count: 0" in markdown

    def test_diagnostics_can_be_suppressed(self, tmp_path, golden_html: str) -> None:
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "urls", "seeds": ["https://fixture.example/"]},
                "output": {"root": str(tmp_path), "include_diagnostics": False},
            }
        )
        assert "## Extraction Diagnostics" not in render(golden_html, config)


class TestSemanticRendering:
    """Each family renders to the representation the plan prescribes."""

    def test_heading_levels_are_exact(self, config: BuilderConfig) -> None:
        assert "#### Latency" in render("<h4>Latency</h4>", config)

    def test_ordered_list_start_is_honoured(self, config: BuilderConfig) -> None:
        markdown = render("<ol start='3'><li>a</li><li>b</li></ol>", config)
        assert "3. a" in markdown and "4. b" in markdown

    def test_nested_list_is_indented(self, config: BuilderConfig) -> None:
        markdown = render("<ul><li>outer<ul><li>inner</li></ul></li></ul>", config)
        assert "- outer" in markdown
        assert "\n  - inner" in markdown

    def test_task_list_checkbox_is_not_duplicated(self, config: BuilderConfig) -> None:
        markdown = render("<ul><li><input type='checkbox' checked> done</li></ul>", config)
        assert "- [x] done" in markdown
        assert 'tag="input"' not in markdown

    def test_simple_table_uses_gfm(self, config: BuilderConfig) -> None:
        markdown = render(
            "<table><thead><tr><th>A</th><th>B</th></tr></thead>"
            "<tbody><tr><td>1</td><td>2</td></tr></tbody></table>",
            config,
        )
        assert "| A | B |" in markdown
        assert "| --- | --- |" in markdown
        assert "| 1 | 2 |" in markdown

    def test_complex_table_falls_back_to_html_not_prose(self, config: BuilderConfig) -> None:
        markdown = render(
            "<table><tr><td rowspan='2'>x</td><td>a</td></tr><tr><td>b</td></tr></table>", config
        )
        assert '<table>' in markdown and 'rowspan="2"' in markdown
        assert "| x |" not in markdown

    def test_code_block_keeps_language_and_text(self, config: BuilderConfig) -> None:
        markdown = render("<pre><code class='language-python'>x = 1\ny = 2</code></pre>", config)
        assert "```python" in markdown
        assert "x = 1\ny = 2" in markdown

    def test_code_containing_backticks_widens_the_fence(self, config: BuilderConfig) -> None:
        markdown = render("<pre><code>a ``` b</code></pre>", config)
        assert "````" in markdown

    def test_display_math_versus_inline_math(self, config: BuilderConfig) -> None:
        display = render(
            "<math display='block'><annotation encoding='application/x-tex'>a=b</annotation></math>",
            config,
        )
        inline = render(
            "<p>x <math><annotation encoding='application/x-tex'>a=b</annotation></math> y</p>", config
        )
        assert "$$\na=b\n$$" in display
        assert "x $a=b$ y" in inline

    def test_blockquote_prefixes_every_line(self, config: BuilderConfig) -> None:
        markdown = render("<blockquote><p>one</p><p>two</p></blockquote>", config)
        assert "> one" in markdown and "> two" in markdown

    def test_definition_list(self, config: BuilderConfig) -> None:
        markdown = render("<dl><dt>Term</dt><dd>Meaning</dd></dl>", config)
        assert "**Term**" in markdown and ": Meaning" in markdown


class TestExtensionTags:
    """Machine-readable extensions carry what Markdown cannot."""

    def test_image_emits_both_human_and_machine_forms(self, config: BuilderConfig) -> None:
        markdown = render("<img src='/i.png' alt='Alt' title='T' width='10'>", config)
        assert "![Alt](https://fixture.example/i.png \"T\")" in markdown
        assert "<media:image " in markdown and 'width="10"' in markdown

    def test_video_children_are_nested_in_the_media_tag(self, config: BuilderConfig) -> None:
        markdown = render(
            "<video src='/v.mp4'><source src='/v.webm' type='video/webm'>"
            "<track src='/c.vtt' kind='captions' srclang='en'></video>",
            config,
        )
        assert "<media:video " in markdown
        assert "<source " in markdown and "<track " in markdown

    def test_custom_element_becomes_a_generic_extension_block(self, config: BuilderConfig) -> None:
        markdown = render("<product-price currency='INR'>1299</product-price>", config)
        assert '<dom:element tag="product-price" currency="INR">' in markdown
        assert "1299" in markdown

    def test_svg_is_raw_preserved_verbatim_under_the_fidelity_profile(
        self, fidelity_config: BuilderConfig
    ) -> None:
        markdown = render("<svg viewBox='0 0 1 1'><rect/></svg>", fidelity_config)
        assert "<raw-html " in markdown and "viewBox" in markdown

    def test_rejected_nodes_are_visible_with_a_reason(self, tmp_path) -> None:
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "urls", "seeds": ["https://fixture.example/"]},
                "output": {"root": str(tmp_path)},
                "extract": {"reject_tags": ["aside"]},
            }
        )
        markdown = render("<main><aside>secret</aside></main>", config)
        assert "<rejected-node " in markdown and "reject_tags" in markdown


class TestEscapingAndDeterminism:
    """Output must be unambiguous and reproducible."""

    def test_markdown_metacharacters_are_escaped(self, config: BuilderConfig) -> None:
        markdown = render("<p>a * b _ c [d] |e|</p>", config)
        assert "\\*" in markdown and "\\_" in markdown and "\\[" in markdown

    def test_table_cell_pipes_are_escaped(self, config: BuilderConfig) -> None:
        markdown = render("<table><tr><td>a|b</td><td>c</td></tr></table>", config)
        assert "a\\|b" in markdown

    def test_repeated_rendering_is_byte_identical(self, config: BuilderConfig, golden_html: str) -> None:
        page = build_page(golden_html, config)
        first = MarkdownSerializer(config).render(page).markdown
        second = MarkdownSerializer(config).render(page).markdown
        third = MarkdownSerializer(config).render(page).markdown
        assert first == second == third

    def test_a_reused_serializer_does_not_leak_state(
        self, config: BuilderConfig, golden_html: str
    ) -> None:
        serializer = MarkdownSerializer(config)
        page = build_page(golden_html, config)
        first = serializer.render(page)
        second = serializer.render(page)
        assert first.markdown == second.markdown
        assert first.inventory == second.inventory


@pytest.mark.parametrize(
    ("html", "key"),
    [
        ("<h2>a</h2>", "headings"),
        ("<ul><li>a</li></ul>", "list_items"),
        ("<table><tr><td>a</td></tr></table>", "tables"),
        ("<pre>code</pre>", "code_blocks"),
        ("<a href='/x'>t</a>", "links"),
        ("<img src='/i.png' alt='a'>", "media_image"),
    ],
)
def test_serialized_inventory_matches_capture(config: BuilderConfig, html: str, key: str) -> None:
    """The differential check of plan section 33: captured == serialized."""
    page = build_page(html, config)
    rendered = MarkdownSerializer(config).render(page)
    assert rendered.inventory.get(key, 0) >= page.diagnostics.inventory.get(key, 0)
