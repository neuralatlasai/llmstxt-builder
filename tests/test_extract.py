"""Tests for the loss-accounted extraction stage.

The central assertion of this file -- repeated under several angles -- is
invariant INV-02: every captured content-bearing node ends in exactly one
preservation state, so ``silent_drop_count`` is always zero.
"""

from __future__ import annotations

import random

import pytest

from llmstxt_builder.config import BuilderConfig
from llmstxt_builder.dom import parse_document
from llmstxt_builder.extract import Extractor
from llmstxt_builder.model import MediaKind, NodeKind, PreservationState


def extract(html: str, config: BuilderConfig | None = None):
    """Parse and extract ``html`` with the reference profile."""
    settings = config or BuilderConfig.from_mapping(
        {"input": {"mode": "urls", "seeds": ["https://fixture.example/page.html"]}}
    )
    document, _ = parse_document(html, profile="stdlib")
    return Extractor(settings, page_id="p1", base_uri="https://fixture.example/page.html").run(document)


def kinds(result, kind: NodeKind) -> list:
    """Return every IR node of ``kind`` in document order."""
    return [node for node in result.root.walk() if node.kind is kind]


# --------------------------------------------------------------------------- #
# The accounting invariant
# --------------------------------------------------------------------------- #


class TestLossAccounting:
    """INV-02: captured nodes == accounted nodes, always."""

    def test_golden_corpus_has_no_silent_drops(self, golden_html: str) -> None:
        result = extract(golden_html)
        assert result.diagnostics.silent_drop_count == 0
        assert result.diagnostics.captured_content_nodes == result.diagnostics.accounted_nodes
        assert result.diagnostics.captured_content_nodes > 30

    @pytest.mark.parametrize("seed", range(12))
    def test_random_dom_trees_are_fully_accounted(self, seed: int) -> None:
        """Property test: arbitrary nested DOM shapes never lose a node."""
        result = extract(_random_html(seed))
        assert result.diagnostics.silent_drop_count == 0

    def test_every_node_carries_exactly_one_preservation_state(self, golden_html: str) -> None:
        result = extract(golden_html)
        states = {node.preservation_state for node in result.root.walk()}
        assert states <= set(PreservationState)
        assert all(isinstance(node.preservation_state, PreservationState) for node in result.root.walk())

    def test_explicit_rejection_is_recorded_with_identity(self) -> None:
        config = BuilderConfig.from_mapping(
            {
                "input": {"mode": "urls", "seeds": ["https://fixture.example/"]},
                "extract": {"reject_tags": ["aside"]},
            }
        )
        result = extract("<main><p>keep</p><aside><p>drop</p></aside></main>", config)
        assert result.diagnostics.rejected_nodes == 1
        rejection = result.diagnostics.rejections[0]
        assert rejection["tag_name"] == "aside"
        assert rejection["source_xpath"]
        assert rejection["reason"]
        assert result.diagnostics.silent_drop_count == 0

    def test_scripts_and_styles_are_counted_not_silently_dropped(self) -> None:
        result = extract("<body><script>x=1</script><style>p{}</style><p>text</p></body>")
        assert result.diagnostics.inventory["non_content_elements"] == 2
        assert result.diagnostics.inventory["skipped_subtree_nodes"] >= 2


# --------------------------------------------------------------------------- #
# Semantic families
# --------------------------------------------------------------------------- #


class TestSemanticFamilies:
    """Each family in plan section 9 keeps its semantics."""

    def test_heading_levels_are_not_repaired(self) -> None:
        result = extract("<h1>a</h1><h4>b</h4>")
        levels = [node.attributes["level"] for node in kinds(result, NodeKind.HEADING)]
        assert levels == ["1", "4"]

    def test_list_ordinal_and_nesting(self) -> None:
        result = extract("<ol start='5'><li>a<ul><li>b</li></ul></li></ol>")
        lists = kinds(result, NodeKind.LIST)
        assert lists[0].attributes["ordered"] == "true"
        assert lists[0].attributes["start"] == "5"
        assert lists[1].attributes["ordered"] == "false"
        assert len(kinds(result, NodeKind.LIST_ITEM)) == 2

    def test_table_cell_spans_are_retained(self) -> None:
        result = extract("<table><tr><td colspan='2' rowspan='3'>x</td></tr></table>")
        cell = kinds(result, NodeKind.TABLE_CELL)[0]
        assert cell.attributes["colspan"] == "2"
        assert cell.attributes["rowspan"] == "3"

    def test_code_language_is_read_from_the_inner_code_element(self) -> None:
        result = extract("<pre><code class='language-python'>x = 1</code></pre>")
        assert kinds(result, NodeKind.CODE_BLOCK)[0].markdown_hint == "python"

    def test_latex_is_preferred_over_mathml(self) -> None:
        result = extract(
            "<math><mi>x</mi><annotation encoding='application/x-tex'>x^2</annotation></math>"
        )
        node = kinds(result, NodeKind.MATH)[0]
        assert node.markdown_hint == "latex"
        assert node.text == "x^2"

    def test_mathml_without_latex_is_raw_preserved(self) -> None:
        result = extract("<math><mi>x</mi></math>")
        node = kinds(result, NodeKind.MATH)[0]
        assert node.preservation_state is PreservationState.RAW_PRESERVED
        assert "<mi>" in node.text

    def test_links_retain_destination_text_and_region(self, golden_html: str) -> None:
        result = extract(golden_html)
        by_text = {link.anchor_text: link for link in result.links}
        assert by_text["Alpha"].resolved_uri == "https://fixture.example/a.html"
        assert by_text["Alpha"].rel == "next"
        assert by_text["Alpha"].source_region.value == "navigation"

    def test_regions_are_labelled_not_deleted(self, golden_html: str) -> None:
        result = extract(golden_html)
        roles = {node.semantic_role.value for node in kinds(result, NodeKind.REGION)}
        assert {"banner", "navigation", "main", "contentinfo"} <= roles

    def test_regions_carry_a_template_fingerprint(self, golden_html: str) -> None:
        result = extract(golden_html)
        assert all(node.attributes.get("template_fingerprint") for node in kinds(result, NodeKind.REGION))

    def test_identical_chrome_shares_a_fingerprint(self) -> None:
        chrome = "<nav><ul><li><a href='/a'>A</a></li></ul></nav>"
        first = extract(f"<body>{chrome}<main><p>one</p></main></body>")
        second = extract(f"<body>{chrome}<main><p>two different words here</p></main></body>")
        assert (
            kinds(first, NodeKind.REGION)[0].attributes["template_fingerprint"]
            == kinds(second, NodeKind.REGION)[0].attributes["template_fingerprint"]
        )


class TestMedia:
    """Invariant INV-08: the full media attribute surface is retained."""

    def test_image_attributes(self) -> None:
        result = extract("<img src='/i.png' alt='A' title='T' width='10' height='20' loading='lazy'>")
        record = result.media[0]
        assert (record.kind, record.alt, record.title) == (MediaKind.IMAGE, "A", "T")
        assert record.width == "10" and record.height == "20"
        assert record.resolved_src == "https://fixture.example/i.png"
        assert record.attributes["loading"] == "lazy"

    def test_video_sources_and_tracks(self) -> None:
        result = extract(
            "<video src='/v.mp4' poster='/p.jpg'>"
            "<source src='/v.webm' type='video/webm'>"
            "<track src='/c.vtt' kind='captions' srclang='en' label='English'></video>"
        )
        record = result.media[0]
        assert record.kind is MediaKind.VIDEO
        assert record.poster.endswith("/p.jpg")
        assert record.sources[0]["type"] == "video/webm"
        assert record.tracks[0]["label"] == "English"

    def test_srcset_candidates_are_captured(self) -> None:
        result = extract("<img src='/a.png' srcset='/a-2x.png 2x, /a-3x.png 3x'>")
        descriptors = {item.get("descriptor") for item in result.media[0].sources}
        assert {"2x", "3x"} <= descriptors

    def test_iframe_is_represented_without_claiming_its_content(self) -> None:
        result = extract("<iframe src='https://embed.example/x' title='E'></iframe>")
        assert result.media[0].kind is MediaKind.EMBED
        assert kinds(result, NodeKind.EMBED)[0].preservation_state is (
            PreservationState.MEDIA_REFERENCED
        )


class TestGenericFallback:
    """Invariant INV-10: unknown tags are handled by content model, not a list."""

    def test_custom_element_keeps_tag_attributes_and_text(self) -> None:
        result = extract("<product-price currency='INR' data-sku='9'>1299</product-price>")
        node = kinds(result, NodeKind.UNKNOWN_ELEMENT)[0]
        assert node.tag_name == "product-price"
        assert node.attributes["currency"] == "INR"
        assert node.attributes["data-sku"] == "9"
        assert node.text_content().strip() == "1299"
        assert node.preservation_state is PreservationState.RAW_PRESERVED

    def test_future_html_element_is_not_dropped(self) -> None:
        result = extract("<selectmenu-2030 role='listbox'><p>choice</p></selectmenu-2030>")
        node = kinds(result, NodeKind.UNKNOWN_ELEMENT)[0]
        assert node.tag_name == "selectmenu-2030"
        assert result.diagnostics.silent_drop_count == 0

    def test_deeply_nested_custom_elements_do_not_recurse(self) -> None:
        html = "<x-a>" * 400 + "deep" + "</x-a>" * 400
        result = extract(html)
        assert "deep" in result.root.text_content()
        assert result.diagnostics.silent_drop_count == 0


class TestStructuredDataAndMetadata:
    """Plan section 9.7."""

    def test_json_ld_is_parsed_and_normalised(self, golden_html: str) -> None:
        result = extract(golden_html)
        assert result.structured_data[0]["format"] == "json-ld"
        assert result.structured_data[0]["value"]["name"] == "Golden"

    def test_invalid_json_ld_is_warned_not_fatal(self) -> None:
        result = extract('<script type="application/ld+json">{not json}</script>')
        assert any("invalid JSON-LD" in warning for warning in result.diagnostics.warnings)

    def test_document_metadata(self, golden_html: str) -> None:
        metadata = extract(golden_html).document_metadata
        assert metadata.title == "Golden Fixture"
        assert metadata.lang == "en"
        assert metadata.description.startswith("Every semantic family")
        assert metadata.canonical_link == "https://fixture.example/page.html"
        assert metadata.opengraph["og:title"] == "Golden"


class TestHashing:
    """Content and structure hashes behave as incremental-build keys."""

    def test_identical_input_gives_identical_hashes(self, golden_html: str) -> None:
        first, second = extract(golden_html), extract(golden_html)
        assert first.content_hash == second.content_hash
        assert first.structure_hash == second.structure_hash

    def test_text_change_moves_content_hash_but_not_structure_hash(self) -> None:
        first = extract("<main><p>alpha</p></main>")
        second = extract("<main><p>beta</p></main>")
        assert first.content_hash != second.content_hash
        assert first.structure_hash == second.structure_hash

    def test_structure_change_moves_structure_hash(self) -> None:
        first = extract("<main><p>alpha</p></main>")
        second = extract("<main><p>alpha</p><p>alpha</p></main>")
        assert first.structure_hash != second.structure_hash


def _random_html(seed: int, *, max_depth: int = 6) -> str:
    """Generate an arbitrary nested document from a fixed seed."""
    rng = random.Random(seed)
    tags = ["div", "p", "span", "ul", "li", "table", "tr", "td", "custom-x", "section", "b", "pre"]

    def node(depth: int) -> str:
        if depth >= max_depth or rng.random() < 0.3:
            return rng.choice(["text", "more text", "<img src='/x.png' alt='a'>", "&amp; entity"])
        tag = rng.choice(tags)
        children = "".join(node(depth + 1) for _ in range(rng.randint(1, 3)))
        return f"<{tag}>{children}</{tag}>"

    return f"<html><body><main>{''.join(node(0) for _ in range(4))}</main></body></html>"
