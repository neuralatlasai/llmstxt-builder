"""Shared fixtures for the llmstxt-builder test suite.

The corpus below is a *golden fixture*: it deliberately contains one instance of
every semantic family the extractor claims to preserve, so a regression in any
family fails a test rather than silently degrading real output.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from llmstxt_builder.config import BuilderConfig

GOLDEN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Golden Fixture</title>
  <meta name="description" content="Every semantic family in one document.">
  <meta property="og:title" content="Golden">
  <link rel="canonical" href="https://fixture.example/page.html">
  <script type="application/ld+json">{"@type":"Article","name":"Golden"}</script>
  <script>var noise = 1;</script>
  <style>p { color: red }</style>
</head>
<body>
  <header><nav><a href="/a.html" rel="next">Alpha</a></nav></header>
  <main>
    <h1>Title</h1>
    <h4>Deep heading</h4>
    <p>Text with <strong>strong</strong>, <em>emphasis</em>, <code>inline</code> and
       <a href="/b.html" title="Bee">a link</a>.</p>
    <ul><li>one</li><li>two<ol start="5"><li>nested</li></ol></li></ul>
    <dl><dt>Term</dt><dd>Definition</dd></dl>
    <table>
      <caption>Simple</caption>
      <thead><tr><th>H1</th><th>H2</th></tr></thead>
      <tbody><tr><td>a</td><td>b</td></tr></tbody>
    </table>
    <table><tr><td rowspan="2">span</td><td>x</td></tr><tr><td>y</td></tr></table>
    <pre><code class="language-python">def f():
    return 1</code></pre>
    <blockquote><p>Quoted.</p></blockquote>
    <img src="/i.png" alt="Alt" title="T" width="10" height="20">
    <audio src="/a.mp3" controls><track src="/a.vtt" kind="captions" srclang="en"></audio>
    <video src="/v.mp4" poster="/p.jpg"><source src="/v.webm" type="video/webm"></video>
    <iframe src="https://embed.example/x" title="Embedded"></iframe>
    <math display="block"><annotation encoding="application/x-tex">e^{i\\pi}+1=0</annotation></math>
    <svg viewBox="0 0 4 4"><rect width="4" height="4"/></svg>
    <custom-widget data-id="7" mode="grid">custom text</custom-widget>
    <details><summary>More</summary><p>Hidden.</p></details>
    <figure><img src="/f.png" alt="Fig"><figcaption>Caption</figcaption></figure>
    <hr>
    <p>Special characters: * _ [ ] | &lt; &gt; &amp; and a pipe|inside.</p>
  </main>
  <footer><p>Footer text</p></footer>
</body>
</html>
"""


@pytest.fixture
def config(tmp_path: Path) -> BuilderConfig:
    """A validated configuration writing into a temporary directory."""
    return BuilderConfig.from_mapping(
        {
            "input": {"mode": "urls", "seeds": ["https://fixture.example/page.html"]},
            "output": {"root": str(tmp_path / "dist")},
            "fetch": {"cache_dir": str(tmp_path / "cache")},
        }
    ).validate()


@pytest.fixture
def fidelity_config(tmp_path: Path) -> BuilderConfig:
    """Archival profile: every raw fragment, link map and ledger inline."""
    return BuilderConfig.from_mapping(
        {
            "input": {"mode": "urls", "seeds": ["https://fixture.example/page.html"]},
            "output": {"root": str(tmp_path / "dist"), "profile": "fidelity"},
            "fetch": {"cache_dir": str(tmp_path / "cache")},
        }
    ).validate()


@pytest.fixture
def golden_html() -> str:
    """The golden HTML corpus."""
    return GOLDEN_HTML


@pytest.fixture
def site_tree(tmp_path: Path) -> Path:
    """A three-page local site with cross-links, mirrored under a public origin."""
    root = tmp_path / "site"
    (root / "docs").mkdir(parents=True)
    (root / "index.html").write_text(
        "<html lang='en'><head><title>Home</title>"
        "<meta name='description' content='The site entry point for testing.'></head>"
        "<body><header><nav><a href='/docs/guide.html'>Guide</a></nav></header>"
        "<main><h1>Home</h1><p>Welcome to the deterministic mirror test fixture.</p></main>"
        "</body></html>",
        encoding="utf-8",
    )
    (root / "docs" / "guide.html").write_text(
        "<html lang='en'><head><title>Guide</title></head><body><main><h1>Guide</h1>"
        "<p>Guide body text long enough to serve as a generated description.</p>"
        "<a href='/index.html'>Home</a></main></body></html>",
        encoding="utf-8",
    )
    (root / "docs" / "legal.html").write_text(
        "<html lang='en'><head><title>Legal</title></head><body><main><h1>Legal</h1>"
        "<p>Terms of use for the fixture site, retained as optional material.</p>"
        "</main></body></html>",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def local_config(tmp_path: Path, site_tree: Path) -> BuilderConfig:
    """Configuration that mirrors :func:`site_tree` under a public origin."""
    return BuilderConfig.from_mapping(
        {
            "input": {
                "mode": "local",
                "root_dir": str(site_tree),
                "base_url": "https://fixture.example/",
                "recursive": True,
            },
            "scope": {"allowed_hosts": ["fixture.example"], "obey_robots_txt": False},
            "output": {"root": str(tmp_path / "dist")},
            "fetch": {"cache_dir": str(tmp_path / "cache")},
            "site": {"optional_patterns": ["/legal"]},
        }
    ).validate()
