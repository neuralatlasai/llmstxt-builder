# llmstxt-builder

A **loss-accounted web-content-to-agent-document compiler**.

It turns a URL set or a local site tree into a deterministic Markdown mirror plus
a standards-conformant [`llms.txt`](https://llmstxt.org) navigation index, and it
**fails the build** rather than silently shipping a lossy corpus.

```text
discovery → canonicalization → acquisition → DOM → loss-accounted extraction
          → PageIR → deterministic Markdown → docs/ mirror + llms.txt + link map
          → validation gate → atomic publication → agent retrieval
```

This is the reference implementation of
[`llms_txt_poc_production_implementation_plan.md`](llms_txt_poc_production_implementation_plan.md).
Every module header names the plan section it implements.

---

## The one idea that matters

"Zero data loss" is not achievable for arbitrary web pages when the output format
is Markdown — canvas pixels, runtime JavaScript state and cross-origin iframe
internals have no Markdown form. So the tool enforces a stricter, *implementable*
invariant instead:

> **No silent semantic loss over the successfully captured page surface.**

Every captured content-bearing node ends in exactly one of four states:

| State | Meaning |
|---|---|
| `NORMALIZED` | converted to deterministic Markdown |
| `MEDIA_REFERENCED` | represented through an explicit `<media:*>` record |
| `RAW_PRESERVED` | kept verbatim in an escaped raw fragment or extension block |
| `REJECTED_WITH_REASON` | recorded with node identity, XPath and a reason |

`silent_drop_count = captured − accounted` must be **0**. It is asserted per page,
reported per build, and gated in CI.

---

## Install

```bash
pip install -e .            # core: no third-party dependency required
pip install -e ".[all]"     # httpx, lxml, playwright, PyYAML, regex
pip install -e ".[dev]"     # pytest, mypy, ruff
```

The core runs on the standard library alone. Optional packages upgrade
individual stages and are detected at runtime:

| Package | Upgrades | Fallback when absent |
|---|---|---|
| `httpx` | pooled async HTTP/2 transport | `urllib` on the thread pool |
| `markdown-it-py` | CommonMark rendering of Markdown sources | `markdown`, `mistune`, then a built-in renderer |
| `PyYAML` | YAML configuration | the same file parsed as JSON |
| `playwright` | Tier C browser rendering | typed diagnostic, build continues |
| `regex` | bounded fuzzy text rules | standard `re` |
| `lxml` | opt-in fast parser profile | `stdlib` profile (the default) |

---

## Quickstart

```bash
# Mirror a local static-site tree
llmstxt-build --local ./public --output dist build

# Crawl explicit URLs
llmstxt-build --seed https://example.com/ --seed https://example.com/docs/ build

# Recursive, bounded crawl from a configuration file
llmstxt-build --config examples/llmstxt-builder.yaml build

# Debug extraction fidelity at node level
llmstxt-build inspect https://example.com/page --nodes | jq .diagnostics
```

Python:

```python
from llmstxt_builder import BuilderConfig, Pipeline

config = BuilderConfig.from_mapping(
    {"input": {"mode": "urls", "seeds": ["https://example.com/"], "recursive": True},
     "scope": {"max_depth": 2, "max_pages": 500}}
)
result = Pipeline(config).run()
assert result.ok, result.report.failures
```

Output:

```text
dist/
├── llms.txt              # agent navigation index (H1 + H2 link sections)
├── link-map.json         # adjacency list: O(V+E), with in/out degrees
├── build-manifest.json   # incremental state (hashes, ETags, output paths)
├── build-report.json     # metrics + validation report
└── docs/                 # recursive Markdown mirror, one file per page
    ├── index.md
    └── api/reference/index.md
```

---

## What a generated page looks like

```markdown
---
source_url: "https://acme.example/index.html"
canonical_url: "https://acme.example/index.html"
page_id: "8558fe2642865be592e62bae"
content_hash: "be84db73e43321951d6555e2f97f2fd8"
structure_hash: "637101ce9fa0594432d4df91ce30dc09"
parser_profile: "stdlib"
captured_at: "2026-08-27T06:33:06+00:00"     # the only volatile field
---

# Acme Robotics

<page-metadata>
  <description>Acme Robotics builds autonomous warehouse systems.</description>
  <structured-data format="json-ld"> … </structured-data>
</page-metadata>

<region role="navigation" template_fingerprint="37d847fcb8086fa9">
- [Home](https://acme.example/index.html)
</region>

<region role="main" template_fingerprint="ba9995349fe90d41">

## Capabilities

| Stage | Budget |
| --- | --- |
| Perception | 12 ms |

![Warehouse robot](https://acme.example/assets/robot.png "AR-9")

<media:image src="/assets/robot.png" resolved_src="…" alt="Warehouse robot"
             width="640" height="480" source_xpath="/html[1]/body[1]/main[1]/figure[1]/img[1]" />

<dom:element tag="product-price" currency="INR">1299</dom:element>

Pipeline throughput is $T = \frac{n}{t}$ units.

</region>

## Outgoing Links
<link-map>
  <link target="…" text="Guide" region="navigation" page_id="…" internal="true" />
</link-map>

## Extraction Diagnostics
- captured_content_nodes: 78
- silent_drop_count: 0
```

Human-readable Markdown and machine-readable attributes coexist: an image emits
both `![alt](src)` **and** a `<media:image>` record, so nothing is traded away for
readability.

---

## Verified demos

Two runs against real inputs, reproducible from the checked-in configurations.

### 1. Bounded crawl of a client-rendered production site

```bash
llmstxt-build --config demo/openai.yaml build
```

`openai.com` is a Next.js application: its static HTML is a shell (10 nodes, 0
links, no title), so this run is the case Tier C exists for.

| | |
|---|---|
| Pages published | 50 (recursive, `max_depth: 2`, `max_pages: 50`) |
| DOM nodes captured | 64,028 |
| **`silent_drop_count`** | **0** |
| Preservation split | 55,404 normalized · 805 media-referenced · 7,819 raw-preserved · 0 rejected |
| Tier C hit rate | 49 / 50 — measured, not assumed |
| Wall clock | 31 s (fetch p50 2.70 s, extract p50 26 ms, serialize p50 5 ms) |
| Gates | accounting 50 · parity 50 · markdown 50 · paths 50 · links 3,904 · **0 failures** |

`robots.txt` is honoured, per-host concurrency is 3 with 0.4 s spacing, and Tier C
is capped at 3 browser contexts independently of the HTTP budget.

The full agent loop closes on this corpus — the plan's final acceptance criterion:

```bash
$ llmstxt-build --config demo/openai.yaml query "safety and security policies"
[Safety]              Safety & responsibility | OpenAI      docs/safety/index.md
[Security And Privacy] Security and privacy at OpenAI       docs/security-and-privacy/index.md
```

`DocumentAdapter` then splits those pages into 848 region-scoped documents, each
carrying `page_id`, `canonical_url` and `region_role`, weighted `main` 1.0 over
`navigation` 0.25 — ranking preference applied at retrieval time, over a document
that still contains every region.

### 2. Documentation repository → agent-ready corpus

```bash
git clone --depth 1 https://github.com/neuralatlasai/System_Architecture_Book.git demo/repo
llmstxt-build --config demo/repo-book.yaml build
```

194 Markdown chapter files with cross-references and figures.

| | |
|---|---|
| Pages published | 194 |
| DOM nodes captured | 48,924 |
| **`silent_drop_count`** | **0** |
| Link graph | 1,964 edges; in-degree ranks the index (top page: 21 inbound) |
| `llms.txt` sections | 16, matching the book's chapter structure |
| Wall clock | 10 s cold · **194/194 reused** on rebuild |
| Rebuild output | **byte-identical** (excluding `captured_at`) |

Markdown sources are rendered to HTML and walked by the *same* extractor, so a
docs repo inherits the accounting, the gates and the determinism guarantee
without a parallel code path. Front matter becomes document metadata, `README.md`
maps to its directory's index, and a local build is bounded by the tree on disk —
a link to a missing file is never silently turned into a network request.

---

## Architecture

The plan's 45-file tree is consolidated into 20 cohesive modules — one per
responsibility, no stage omitted.

| Module | Responsibility | Plan section |
|---|---|---|
| `config.py` | typed, frozen configuration + fingerprint | 31 |
| `errors.py` | flat, machine-readable error taxonomy | — |
| `telemetry.py` | counters, latency summaries, structured logs | 32 |
| `model.py` | **PageIR**, IRNode, preservation states, side tables | 4 |
| `hashing.py` | content/structure hashes, SimHash + banded LSH | 14, 19 |
| `urlkit.py` | canonicalization, scope guard, RFC 9309 robots, `docs/` path mapping | 5, 16 |
| `dom.py` | decoding + two tolerant parser profiles | 7 |
| `fetch.py` | Tier A/B/C acquisition, cache, retries, robots | 6, 20 |
| `extract.py` | single-pass loss-accounted DOM → PageIR | 8–12 |
| `serialize.py` | deterministic PageIR → Markdown | 9–11, 15 |
| `llmstxt.py` | `llms.txt` root + subpath index generation | 17 |
| `linkmap.py` | adjacency-list site graph, in-degree | 18 |
| `manifest.py` | incremental state + atomic publication | 19, 22 |
| `validate.py` | accounting, parity, structure, link, determinism gates | 23, 24 |
| `pipeline.py` | frontier, concurrency, reuse, orchestration | 5, 19–22, 28 |
| `markdown_source.py` | Markdown/front-matter ingestion for docs repositories | 1 (input modes) |
| `agent.py` | framework-neutral document adapter, region weighting | 25, 26 |
| `cli.py` | `build`/`crawl`/`validate`/`diff`/`inspect`/`query` | 30 |

### Why a PageIR instead of `DOM → Markdown`

A direct converter fuses parsing, cleanup, structural interpretation, provenance
and serialization into one irreversible pass. The PageIR separates them, which is
what makes node-level accounting, deterministic hashing, extraction tests that
don't parse Markdown, and alternative serializers possible at all.

### Algorithm choices

| Problem | Chosen | Rejected, and why |
|---|---|---|
| Traversal | priority-aware **BFS** over a bounded queue | recursive DFS — deep paths dominate, no depth control |
| DOM walk | iterative preorder, explicit ENTER/EXIT stack, `O(N)` | recursion — `RecursionError` on CMS-generated depth |
| Extraction | semantic dispatch + **generic fallback** | tag allow-list — guarantees future data loss |
| Boilerplate | preserve + label + template fingerprint | readability extraction — deletes the requested content |
| Exact duplicates | BLAKE2b content hash, `O(L)` | pairwise comparison |
| Near duplicates | 64-bit SimHash + banded LSH, expected `O(P)` | all-pairs — `4.05×10⁹` comparisons at 90K pages |
| Link graph | adjacency list, `O(V+E)` | adjacency matrix — `O(V²)` on a sparse graph |
| Fetching | pooled async HTTP, browser as **fallback** | browser-first — 2–3 orders of magnitude more CPU/page |
| Rebuild | conditional fetch + hashes + manifest | full rebuild every deploy |
| Publication | temp → validate → fsync → `os.replace` | overwrite in place — a failure destroys the last good artifact |

Structure hashes and region template fingerprints are folded upward as a **Merkle
digest during the extraction pass itself** — no second traversal.

---

## Validation gates

A page that fails validation is **never written** (INV-13). A build that fails any
build-level gate exits non-zero.

| Gate | Asserts |
|---|---|
| `accounting` | `silent_drop_count == 0` per page |
| `parity` | every captured heading/list/table/link/media/math survives serialization |
| `markdown_structure` | front matter present, H1 present, extension tags balanced |
| `paths` | no two canonical pages map to one output path (case-insensitively) |
| `links` | every published internal target resolves to a published artifact |
| `llms_txt_structure` | H1 first, H2 sections, every list item carries a hyperlink |
| `determinism` | re-serialization is byte-identical modulo `captured_at` |

The determinism gate is not decoration — it caught two real ordering bugs during
development, where duplicate status and derived descriptions were being written to
the page *after* it had been rendered.

---

## Scale posture

Nothing in the design needs replacing between 10 URLs and 90K:

* pages stream `fetch → parse → IR → serialize → persist → release`; the node tree
  is dropped after publication, so resident memory is bounded by concurrency, not
  by corpus size;
* only compact global state is retained (visited set, frontier, manifest,
  adjacency list, fingerprints);
* a fixed worker pool drains the frontier — never one unbounded task per URL;
* global **and** per-host concurrency bounds, plus per-host politeness spacing;
* conditional requests and a content-addressed response cache make rebuilds cheap;
* `robots.txt` is honoured by default, with an **RFC 9309** matcher (`*`/`$`
  wildcards, longest-match-wins, Allow-beats-Disallow on ties) — the standard
  library's parser implements none of that, so delegating to it would mean
  reporting "robots honoured" while ignoring most real-world rules;
* a host's published `Crawl-delay` overrides a faster local setting, and a `429`
  or `503` applies **adaptive backpressure to the whole origin** (honouring
  `Retry-After`, doubling the per-host spacing up to a ceiling) rather than
  retrying one URL at the rate that was just refused.

Cost is approximately `O(B + N + E + M)` in downloaded bytes, DOM nodes, links and
media. At 90K pages the dominant term is network and render latency, not the DOM
walk — which is why browser avoidance, connection reuse and incremental rebuild
are the optimisations that actually pay.

---

## Known limitations (stated, not hidden)

* **`lxml` is opt-in, not automatic.** libxml2's element table predates HTML5 and
  silently drops some HTML5-only void elements (`<track>` among them), which would
  violate INV-08. `parser_profile: auto` therefore resolves to `stdlib`. Choose
  `lxml` explicitly when parse CPU is genuinely your bottleneck and you have
  verified the gap does not affect your corpus.
* **Markdown cannot represent everything.** Canvas/WebGL pixels, runtime JS state,
  cross-origin iframe internals and un-triggered lazy content are outside the
  capture surface entirely — they are not "preserved", they were never captured.
  The contract covers what *was* captured.
* **`trailing_slash_policy` defaults to `preserve`** because the canonical URL is
  also the URL that gets fetched; `canonical`/`strip` merge `/p` and `/p/` into one
  identity but change what is requested.
* **Cross-origin embedded content is referenced, not extracted**, unless it was
  separately fetched and admitted by scope policy.
* Near-duplicate detection *reports* candidates; it does not delete pages.

---

## Development

```bash
python -m pytest -q          # 217 tests
python -m ruff check .
python -m mypy llmstxt_builder
```

The suite includes a golden HTML corpus containing one instance of every semantic
family, property tests over randomly generated DOM trees (asserting the accounting
invariant on arbitrary shapes), differential capture-vs-serialized inventory
checks, and an end-to-end build asserting each of the plan's POC acceptance
criteria, plus a Markdown-repository build asserting that a docs corpus inherits
every guarantee.

```bash
# Reproduce the example build
llmstxt-build --config examples/llmstxt-builder.yaml --output .dist build
```

## License

Apache-2.0.
