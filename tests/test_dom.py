"""Tests for HTML decoding and the two tolerant parser profiles."""

from __future__ import annotations

import pytest

from llmstxt_builder.dom import (
    NodeType,
    available_profiles,
    decode_html,
    parse_document,
    to_html,
)

PROFILES = available_profiles()


def _tags(node: object) -> list[str]:
    """Return the tag names of an element subtree in document order."""
    return [item.tag for item in node.find_all("li")]  # type: ignore[attr-defined]


class TestDecoding:
    """Encoding detection follows the HTML sniffing order."""

    def test_bom_wins_over_declared_charset(self) -> None:
        text, encoding = decode_html("﻿<p>x</p>".encode(), declared_charset="latin-1")
        assert text.endswith("<p>x</p>")
        assert encoding == "utf-8-sig"

    def test_meta_charset_is_honoured(self) -> None:
        raw = '<meta charset="cp1252"><p>caf\xe9</p>'.encode("cp1252")
        text, encoding = decode_html(raw)
        assert "café" in text
        assert encoding == "cp1252"

    def test_decoding_never_raises_on_invalid_bytes(self) -> None:
        text, encoding = decode_html(b"\xff\xfe\x00<p>", declared_charset="utf-8")
        assert isinstance(text, str)
        assert encoding

    def test_empty_input(self) -> None:
        assert decode_html(b"") == ("", "utf-8")


@pytest.mark.parametrize("profile", PROFILES)
class TestParserProfiles:
    """Both profiles must produce equivalent structure for valid HTML."""

    def test_headings_and_text_survive(self, profile: str) -> None:
        root, used = parse_document("<html><body><h3>Hi</h3><p>Body</p></body></html>", profile=profile)
        assert used == profile
        assert root.find_all("h3")[0].text_content() == "Hi"
        assert root.find_all("p")[0].text_content() == "Body"

    def test_attributes_are_lowercased_and_kept(self, profile: str) -> None:
        root, _ = parse_document('<a HREF="/x" Data-Id="7">t</a>', profile=profile)
        anchor = root.find_all("a")[0]
        assert anchor.attrs["href"] == "/x"
        assert anchor.attrs["data-id"] == "7"

    def test_comments_are_retained(self, profile: str) -> None:
        root, _ = parse_document("<body><!-- note --><p>x</p></body>", profile=profile)
        comments = [n for n in _walk(root) if n.type is NodeType.COMMENT]
        assert any("note" in n.text for n in comments)

    def test_xpaths_are_positional_and_unique(self, profile: str) -> None:
        root, _ = parse_document("<body><p>a</p><p>b</p></body>", profile=profile)
        paths = [node.xpath for node in root.find_all("p")]
        assert paths[0] != paths[1]
        assert paths[1].endswith("p[2]")


class TestStdlibRecovery:
    """The compatibility profile implements explicit HTML recovery rules."""

    def test_unclosed_paragraphs_are_implicitly_closed(self) -> None:
        root, _ = parse_document("<body><p>one<p>two</body>", profile="stdlib")
        assert len(root.find_all("p")) == 2

    def test_unclosed_list_items(self) -> None:
        root, _ = parse_document("<ul><li>a<li>b<li>c</ul>", profile="stdlib")
        assert len(root.find_all("li")) == 3

    def test_table_cell_recovery(self) -> None:
        root, _ = parse_document("<table><tr><td>a<td>b<tr><td>c</table>", profile="stdlib")
        assert len(root.find_all("tr")) == 2
        assert len(root.find_all("td")) == 3

    def test_stray_end_tag_is_ignored(self) -> None:
        root, _ = parse_document("<body></div><p>survivor</p></body>", profile="stdlib")
        assert root.find_all("p")[0].text_content() == "survivor"

    def test_html5_void_elements_are_preserved(self) -> None:
        """The default profile must not drop HTML5-only void elements (INV-08)."""
        root, _ = parse_document(
            "<video src='v.mp4'><track src='c.vtt' kind='captions'></video>", profile="stdlib"
        )
        assert len(root.find_all("track")) == 1

    def test_script_body_is_not_parsed_as_markup(self) -> None:
        root, _ = parse_document("<script>if (a < b) { x(); }</script>", profile="stdlib")
        assert "a < b" in root.find_all("script")[0].text_content()


class TestRawSerialization:
    """Raw preservation must round-trip deterministically."""

    def test_attributes_are_sorted_and_quoted(self) -> None:
        root, _ = parse_document("<svg b='2' a='1'><rect/></svg>", profile="stdlib")
        markup = to_html(root.find_all("svg")[0])
        assert markup.startswith('<svg a="1" b="2">')

    def test_case_sensitive_svg_attributes_are_restored(self) -> None:
        root, _ = parse_document("<svg viewBox='0 0 1 1'></svg>", profile="stdlib")
        assert 'viewBox="0 0 1 1"' in to_html(root.find_all("svg")[0])

    def test_truncation_is_reported(self) -> None:
        root, _ = parse_document(f"<div>{'x' * 500}</div>", profile="stdlib")
        markup = to_html(root.find_all("div")[0], max_chars=50)
        assert "truncated" in markup

    def test_text_is_escaped(self) -> None:
        root, _ = parse_document("<div>&lt;script&gt;</div>", profile="stdlib")
        assert "&lt;script&gt;" in to_html(root.find_all("div")[0])


def _walk(node: object) -> list:
    """Return every node of a subtree in document order."""
    found = []
    stack = [node]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(reversed(current.children))  # type: ignore[attr-defined]
    return found


def test_unknown_profile_is_rejected() -> None:
    with pytest.raises(Exception, match="unknown parser profile"):
        parse_document("<p>x</p>", profile="nonexistent")


def test_auto_profile_resolves_to_the_fidelity_reference() -> None:
    """``auto`` must not silently choose a profile that drops HTML5 elements."""
    assert parse_document("<p>x</p>", profile="auto")[1] == "stdlib"
