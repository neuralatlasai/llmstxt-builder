# LLM.TXT POC — Production-Grade Custom Python Module Implementation Plan

**Document type:** Technical implementation plan  
**Primary objective:** Generate an agent-consumable, structurally faithful Markdown representation of a website and a standards-conformant `llms.txt` index, first for 10 URLs and later for recursively discovered sites with ~80K–90K+ pages.

---

## 0. Source Boundary and Truth Contract

### 0.1 What is defined by the llms.txt proposal

The llms.txt v2 proposal defines a small Markdown file, normally located at `/llms.txt` or at a subpath, that provides site/project context and links to LLM-friendly resources.

A conforming `llms.txt` has, in order:

1. Optional BOM.
2. H1 project/site title — the only required section.
3. Optional blockquote summary.
4. Optional non-heading Markdown information.
5. Zero or more H2 sections containing Markdown link lists.
6. Each list item has a required `[name](url)` hyperlink and may include a description.
7. A subpath `llms.txt` covers URLs under that path; the most specific applicable file should be used.
8. LLM-friendly Markdown representations may be published by appending or replacing the original page extension with `.md`.
9. `rel="alternate" type="text/markdown"` can identify the Markdown representation.
10. `rel="describedby"` can identify the applicable `llms.txt`.
11. Agents are expected to inspect/search `llms.txt`, select relevant links, and fetch detailed LLM-friendly pages on demand.

### 0.2 What the proposal does **not** define

The llms.txt proposal does **not** prescribe:

- a crawler;
- DOM extraction algorithms;
- browser rendering;
- boilerplate handling;
- JavaScript execution;
- recursive site discovery;
- media serialization;
- custom Markdown tags;
- duplicate detection;
- similarity matching;
- incremental builds;
- caching;
- concurrency;
- retry logic;
- CI/CD technology;
- agent framework;
- vector database;
- ranking algorithm;
- SEO/AEO ranking behavior.

All such mechanisms below are **custom module engineering decisions**, not claims about the llms.txt specification.

### 0.3 Losslessness contract

“Zero data loss” is not physically achievable for arbitrary websites if the output format is restricted to plain Markdown.

Modern webpages can contain state and information that Markdown cannot natively represent, including:

- Canvas/WebGL pixels and scene state;
- runtime JavaScript objects;
- application state not present in the DOM;
- cross-origin iframe internals;
- CSS-generated content;
- Shadow DOM inaccessible to the capture mechanism;
- binary image/audio/video payloads;
- interactive forms and user state;
- streamed content not loaded during capture.

Therefore this module defines a stricter implementable invariant:

> **No silent semantic loss over the successfully captured page surface.**

Every captured node MUST end in exactly one of the following states:

1. **NORMALIZED** — converted to deterministic Markdown;
2. **MEDIA-REFERENCED** — represented through an explicit media record;
3. **RAW-PRESERVED** — preserved in an escaped raw-fragment block when lossless Markdown conversion is not possible;
4. **REJECTED-WITH-REASON** — recorded as an extraction error with node identity and reason.

Dropping a captured content-bearing node without one of these outcomes is a build failure.

---

# 1. Objective

Build a custom Python package that transforms:

```text
URL set / local website tree
        ↓
discovery + canonicalization
        ↓
HTTP/static/browser acquisition
        ↓
DOM construction
        ↓
loss-accounted semantic extraction
        ↓
canonical page intermediate representation
        ↓
Markdown serialization
        ↓
recursive docs/ mirror
        ↓
llms.txt + link maps
        ↓
validation
        ↓
build/deploy checkpoint
        ↓
agent-facing document source
```

Initial POC:

```text
10 explicitly supplied URLs
```

Target operating regime:

```text
80K–90K+ recursively reachable pages
```

Input modes:

- public HTTPS URLs;
- authenticated URLs if an explicit credential adapter is later provided;
- localhost;
- local static-site/build directory;
- mixed HTML/document assets reachable from a site tree.

Output:

```text
dist/
├── llms.txt
├── link-map.json
└── docs/
    └── ... recursive Markdown mirror ...
```

The `docs/` tree contains page-level Markdown representations. Non-Markdown machine indexes should remain outside `docs/` if the requirement that `docs/` contain only generated Markdown is retained.

---

# 2. Non-Negotiable Engineering Invariants

| ID | Invariant |
|---|---|
| INV-01 | Every accepted source page has one deterministic canonical page ID. |
| INV-02 | Every successfully captured content-bearing DOM node is converted, media-referenced, raw-preserved, or explicitly rejected. |
| INV-03 | No extraction stage silently deletes unknown tags. |
| INV-04 | Heading levels H1–H6 are retained. |
| INV-05 | Ordered and unordered list semantics are retained. |
| INV-06 | Table row/column semantics are retained where representable. |
| INV-07 | Anchor destination, anchor text, and page relationship are retained. |
| INV-08 | Images, audio, video, source tracks, captions, alt text, title, dimensions, MIME hints, poster frames, and accessible labels are retained when present in the capture surface. |
| INV-09 | Equations are retained as source MathML/LaTeX/text fallback rather than flattened silently. |
| INV-10 | Unknown/custom elements are handled generically by content model, not by a finite hard-coded tag allow-list. |
| INV-11 | Output is deterministic for identical normalized input and configuration. |
| INV-12 | Rebuilds are incremental: unchanged pages do not require full reprocessing. |
| INV-13 | A page is not published into the final docs set unless structural and loss-accounting validation passes. |
| INV-14 | The crawler is bounded by an explicit scope policy; recursive crawling never means “crawl the Internet.” |
| INV-15 | `llms.txt` remains a concise navigation/index layer; full page content lives in linked Markdown documents. |

---

# 3. Package Architecture

```text
llmstxt_builder/
├── config/
│   ├── schema.py
│   └── defaults.py
├── input/
│   ├── url_source.py
│   └── local_source.py
├── discovery/
│   ├── frontier.py
│   ├── scope.py
│   ├── canonicalize.py
│   └── link_graph.py
├── fetch/
│   ├── async_http.py
│   ├── static_file.py
│   ├── browser_fallback.py
│   ├── cache.py
│   └── retry.py
├── parse/
│   ├── html_parser.py
│   ├── dom_walk.py
│   └── metadata.py
├── extract/
│   ├── block_classifier.py
│   ├── text.py
│   ├── headings.py
│   ├── lists.py
│   ├── tables.py
│   ├── code.py
│   ├── math.py
│   ├── media.py
│   ├── links.py
│   ├── structured_data.py
│   └── unknown_nodes.py
├── ir/
│   ├── page_ir.py
│   ├── nodes.py
│   └── provenance.py
├── normalize/
│   ├── whitespace.py
│   ├── urls.py
│   ├── template_fingerprint.py
│   ├── duplicate.py
│   └── regex_rules.py
├── serialize/
│   ├── markdown.py
│   ├── media_tags.py
│   └── raw_fallback.py
├── llms/
│   ├── build_llms_txt.py
│   ├── sectioning.py
│   └── alternate_links.py
├── build/
│   ├── incremental.py
│   ├── manifest.py
│   └── atomic_publish.py
├── validate/
│   ├── coverage.py
│   ├── markdown.py
│   ├── links.py
│   ├── determinism.py
│   └── loss_accounting.py
├── agent/
│   └── document_adapter.py
└── cli.py
```

The central architectural decision is an explicit **Page Intermediate Representation (PageIR)**. Direct `DOM -> Markdown` conversion is rejected because it couples parsing, cleanup, structural interpretation, deduplication, provenance, and serialization into one irreversible pass.

---

# 4. Core Data Model: PageIR

```python
PageIR(
    page_id,
    source_uri,
    canonical_uri,
    fetch_metadata,
    document_metadata,
    nodes,
    outgoing_links,
    media,
    structured_data,
    provenance,
    diagnostics,
    content_hash,
    structure_hash,
)
```

Each extracted node:

```python
IRNode(
    node_id,
    kind,
    tag_name,
    attributes,
    text,
    children,
    source_xpath,
    source_order,
    semantic_role,
    markdown_hint,
    preservation_state,
)
```

`preservation_state ∈ {NORMALIZED, MEDIA_REFERENCED, RAW_PRESERVED, REJECTED_WITH_REASON}`.

This intermediate representation enables:

- deterministic output;
- extraction testing independent of Markdown;
- alternative serializers later;
- loss-accounting;
- incremental hashing;
- structural diffing;
- agent-oriented metadata without polluting extraction logic.

---

# 5. URL Discovery and Recursive Site Mapping

## 5.1 Initial POC

For the first run:

```text
Frontier = exactly the supplied 10 URLs
```

No implicit expansion is required unless `recursive=true`.

## 5.2 Production recursive mode

Use a **bounded graph traversal with canonicalized URLs and an O(1)-average visited set**.

Recommended traversal:

```text
priority-aware BFS
```

rather than naïve recursive DFS.

### Why

BFS provides:

- predictable crawl-depth control;
- natural parent/child website hierarchy;
- earlier coverage of high-level navigation;
- easy partitioning into a concurrent work queue;
- no Python recursion-depth risk.

DFS is not wrong, but it is inferior as the primary large-site scheduler because deep paths can dominate the crawl and complicate breadth-oriented hierarchy discovery.

## 5.3 URL canonicalization

Canonicalization MUST occur before visited-set insertion.

Normalization candidates:

- scheme and host case normalization;
- default port removal;
- fragment removal for network fetch identity;
- path dot-segment normalization;
- configurable trailing-slash policy;
- query parameter filtering using explicit policy;
- `<link rel="canonical">` reconciliation after fetch.

Do **not** globally delete query strings: many sites use queries to identify real pages.

## 5.4 Scope guard

```text
accept(url) =
    allowed_scheme
∧   allowed_host/path
∧   !deny_rule(url)
∧   crawl_depth <= max_depth
∧   url_count <= max_pages
```

Recursive traversal without this scope guard is operationally unsafe.

---

# 6. Fetch Layer

## 6.1 Multi-tier acquisition strategy

Use progressive acquisition rather than rendering every page in a browser.

### Tier A — Static/local file reader

For local site trees:

```text
Path.read_bytes() → encoding detection → parser
```

No network stack should be invoked.

### Tier B — asynchronous HTTP fetch

Default network path:

```text
connection pooling
+ persistent sessions
+ HTTP/2 where supported
+ bounded concurrency
+ per-host rate limiting
+ timeout budget
+ redirects
+ compression
+ conditional requests
```

### Tier C — browser fallback

Only when static acquisition is insufficient:

- empty/near-empty meaningful DOM;
- SPA shell;
- explicit configuration;
- content appears only after JavaScript;
- required client rendering.

Browser execution is expensive. Running a full browser for 90K URLs by default is a major throughput and memory failure.

## 6.2 Fetch decision

```text
HTTP capture
    ↓
content sufficiency test
    ├── sufficient → parse
    └── insufficient + renderable → browser fallback
```

## 6.3 Conditional re-fetch

Persist:

- ETag;
- Last-Modified;
- normalized content hash;
- capture timestamp.

Use conditional HTTP requests when possible.

---

# 7. DOM Construction Strategy

A standards-capable HTML parser should construct a recoverable DOM/tree from malformed real-world HTML.

The architecture SHOULD support two parser profiles:

1. **Fast path parser** for high-throughput HTML.
2. **Compatibility path parser** for malformed or edge-case documents.

The parser output is not trusted as the final semantics. It feeds the deterministic DOM walk and PageIR construction.

---

# 8. Generic DOM Extraction Algorithm

## 8.1 Design principle

Do not implement extraction as:

```python
if tag == "p": ...
elif tag == "h1": ...
elif ...
else:
    drop()
```

That design guarantees future data loss.

Instead use a **semantic dispatch + generic fallback**:

```text
DOM node
   ↓
known semantic family?
   ├── yes → specialized extractor
   └── no
        ↓
    content-bearing?
       ├── yes → generic container extraction
       └── no  → metadata/raw preservation decision
```

## 8.2 Iterative preorder traversal

Use an explicit stack rather than Python recursion.

Pseudo-algorithm:

```text
INPUT: DOM root R

stack ← [(R, ENTER)]
order ← 0

while stack ≠ ∅:
    node, phase ← pop(stack)

    if phase = ENTER:
        order ← order + 1
        classification ← classify(node)

        emit/open IR representation

        push(node, EXIT)

        for child in reverse(node.children):
            push(child, ENTER)

    else:
        close/finalize node representation

OUTPUT: ordered PageIR node stream
```

### Complexity

For `N` DOM nodes:

```text
Time  = O(N)
Space = O(H + K)
```

where:

- `H` = effective DOM depth for traversal stack;
- `K` = retained PageIR/output state.

This is preferable to repeated subtree queries that can accidentally approach `O(N²)`.

---

# 9. Semantic Node Families

Specialized conversion is justified only where the DOM carries semantics that Markdown or agent-oriented markup can preserve explicitly.

## 9.1 Text and blocks

Handle:

- paragraphs;
- line breaks;
- quotes;
- preformatted text;
- code;
- emphasis;
- strong text;
- strike/insert/delete semantics where available;
- definition lists;
- details/summary;
- address;
- figure/figcaption;
- time;
- abbreviations;
- citations.

## 9.2 H1–H6

Preserve exact heading level:

```html
<h4>Latency</h4>
```

→

```md
#### Latency
```

Do not automatically “repair” heading hierarchy in the fidelity representation.

If an agent-optimized view later wants hierarchy normalization, that should be a separate transformation.

## 9.3 Lists

Preserve:

- ordered vs unordered;
- nesting;
- ordinal starts if present;
- checkbox/task state if present;
- list item order.

## 9.4 Tables

Preferred representation:

1. GitHub-style Markdown table when structurally safe.
2. HTML table embedded inside Markdown when rowspan/colspan or complex cell structure would be corrupted by Markdown.
3. Raw-preserved fragment as last resort.

Flattening a complex table into prose is forbidden under the loss-accounting contract.

## 9.5 Code

Preserve:

- language hints from class/data attributes;
- exact code text;
- line breaks;
- inline code vs block code.

## 9.6 Math

Preservation order:

```text
source LaTeX
    >
MathML
    >
accessible text
    >
raw fragment
```

Never OCR an equation already represented as MathML/LaTeX.

## 9.7 Structured data

Capture relevant embedded machine-readable content:

- JSON-LD;
- microdata-derived values if exposed;
- RDFa-derived values if exposed;
- OpenGraph;
- document metadata.

Large JSON-LD blocks can be retained in fenced blocks or normalized structured sections.

---

# 10. Media Representation

Markdown alone cannot preserve complete media semantics. Use deterministic extension tags inside Markdown.

## 10.1 Image

```md
<media:image
  src="..."
  resolved_src="..."
  alt="..."
  title="..."
  width="..."
  height="..."
  loading="..."
  source_xpath="..."
/>
```

If normal Markdown rendering is useful, emit both:

```md
![alt](resolved-url "title")

<media:image ... />
```

The first is human/LLM-friendly; the second preserves machine-readable attributes.

## 10.2 Audio

```md
<media:audio
  src="..."
  type="..."
  controls="true"
  preload="..."
  source_xpath="..."
>
  <source src="..." type="..." />
  <track src="..." kind="captions" srclang="..." label="..." />
</media:audio>
```

## 10.3 Video

```md
<media:video
  src="..."
  poster="..."
  width="..."
  height="..."
  controls="true"
  source_xpath="..."
>
  <source src="..." type="..." />
  <track src="..." kind="captions" srclang="..." label="..." />
</media:video>
```

## 10.4 iframe/embed/object

Represent explicitly:

```md
<embed
  tag="iframe"
  src="..."
  title="..."
  sandbox="..."
  source_xpath="..."
/>
```

Do not claim that cross-origin embedded content itself was extracted unless it was separately fetched and admitted by scope policy.

---

# 11. Unknown and Future HTML/Custom Tags

Future tags and framework-specific custom elements are handled by a generic preservation rule.

For an unknown element:

```text
1. retain tag name;
2. retain safe/meaningful attributes;
3. recursively extract children;
4. retain text;
5. preserve source location/order;
6. if serialization would lose structure, emit a generic XML-style extension block;
7. if still not representable, emit escaped raw HTML.
```

Example:

```html
<product-price currency="INR">1299</product-price>
```

→

```md
<dom:element tag="product-price" currency="INR">
1299
</dom:element>
```

This is more generalizable than predicting all future HTML tags.

---

# 12. Boilerplate Policy

The project requirement explicitly asks to capture boilerplate rather than discard it.

Therefore do **not** use readability-style extraction as the canonical page representation.

Maintain semantic regions:

```text
<header>
<nav>
<main>
<aside>
<footer>
cookie/banner
modal
repeated site chrome
```

and encode the region identity.

Example:

```md
<region role="navigation" template_fingerprint="...">
...
</region>
```

This provides two later consumption modes without destroying source information:

```text
Fidelity mode: all captured regions
Agent retrieval mode: caller may weight main content > repeated chrome
```

Boilerplate deduplication may reduce storage through shared fingerprints/indexing, but the logical page representation must retain the fact that the region exists.

---

# 13. Regex Usage — Exact Role

Use Python's advanced `regex` package only where pattern/fuzzy matching is actually the correct abstraction.

Appropriate uses:

- whitespace/control normalization;
- URL/path pattern classification;
- framework-generated class normalization;
- repeated identifier masking;
- template token normalization;
- bounded fuzzy matching of known short strings/patterns;
- extraction of embedded data from controlled textual patterns;
- equivalence rules for near-identical template snippets.

Do **not** use regex to parse the full HTML document.

Do **not** use fuzzy regex as the primary semantic similarity or large-scale duplicate-detection algorithm.

## 13.1 Example bounded fuzzy rule

For known short template text:

```text
(pattern){e<=k}
```

where `e` bounds edit errors.

This is useful when the expected pattern is known.

It is not a replacement for scalable document fingerprinting.

---

# 14. Duplicate and Near-Duplicate Detection

Large recursive sites commonly generate:

- print versions;
- tracking-parameter variants;
- locale variants;
- paginated views;
- faceted navigation;
- templated duplicate pages.

Use a staged approach.

## 14.1 Exact duplicate

```text
normalized_content_hash = cryptographic_hash(canonical_content_bytes)
```

Expected:

```text
O(L)
```

per page of content length `L`.

## 14.2 Structural/template fingerprint

Hash normalized structural tokens:

```text
(tag, role, normalized-attribute-class, child-shape)
```

This identifies common template chrome.

## 14.3 Near duplicate

Use compact fingerprints such as SimHash/MinHash-style signatures over token/shingle features if near-duplicate elimination is required.

Do not perform all-pairs page similarity.

For `P` pages:

```text
all-pairs = O(P²)
```

At `P = 90,000`:

```text
P(P-1)/2 ≈ 4.05 × 10^9 comparisons
```

which is an invalid default design.

Use bucketed/indexed candidate generation so only likely duplicates are compared.

---

# 15. Markdown Serialization Contract

Each page Markdown document should be self-describing.

Recommended structure:

```md
---
source_url: ...
canonical_url: ...
page_id: ...
captured_at: ...
content_hash: ...
structure_hash: ...
title: ...
lang: ...
---

# Page Title

<page-metadata>
...
</page-metadata>

<region role="header">
...
</region>

<region role="navigation">
...
</region>

<region role="main">
...
</region>

<region role="aside">
...
</region>

<region role="footer">
...
</region>

## Outgoing Links

<link-map>
...
</link-map>

## Extraction Diagnostics

...
```

A production configuration may omit verbose diagnostics from published Markdown while retaining them in the build manifest, but the POC should keep them visible until fidelity is proven.

---

# 16. Recursive `docs/` Mapping

Canonical URL:

```text
https://example.com/products/ai/model?lang=en
```

should map deterministically.

Recommended path policy:

```text
docs/
└── products/
    └── ai/
        └── model/
            └── index.md
```

Query variants must not collide. If queries are admitted as distinct page identities, use a deterministic suffix derived from canonical query identity:

```text
index__q_<short-hash>.md
```

Rules:

- sanitize filesystem-invalid characters;
- detect case-insensitive collisions;
- bound path-component length;
- use deterministic hash suffix on collision;
- preserve source URL in front matter.

For extension-backed pages:

```text
/docs/api/reference.html
```

may become:

```text
docs/api/reference.md
```

or:

```text
docs/api/reference/index.md
```

Select one policy globally; do not mix layouts nondeterministically.

---

# 17. `llms.txt` Generation

`llms.txt` is **not** the full crawl dump.

It is the agent navigation layer.

Example generated shape:

```md
# Example Site

> Concise description of the site and the generated LLM-friendly documentation.

The linked resources are generated Markdown representations of the source website.

## Core

- [Home](https://example.com/index.md): Main site entry point.
- [Product](https://example.com/product/index.md): Product documentation.

## API

- [API Overview](https://example.com/api/index.md): API documentation entry point.

## Optional

- [Legal](https://example.com/legal/index.md): Secondary legal information.
```

For a large site, a single root `llms.txt` containing 90K links defeats the purpose of a concise agent-oriented navigation file.

Use hierarchical subpath files where useful:

```text
/llms.txt
/docs/llms.txt
/api/llms.txt
/products/llms.txt
```

The v2 proposal explicitly supports subpath coverage.

---

# 18. Link Map

Maintain a directed graph:

```text
G = (V, E)
```

where:

- `V` = canonical pages;
- `E` = hyperlinks discovered between accepted pages.

For each edge:

```text
(source_page_id,
 target_uri,
 target_page_id?,
 anchor_text,
 rel,
 source_region,
 source_xpath)
```

Storage representation:

```text
adjacency list
```

not an adjacency matrix.

For `V` pages and `E` links:

```text
Space = O(V + E)
```

An adjacency matrix costs:

```text
O(V²)
```

and is unacceptable for sparse websites at 90K pages.

---

# 19. Incremental Build Algorithm

Persist a manifest:

```text
canonical_uri
→ {
    etag,
    last_modified,
    content_hash,
    structure_hash,
    output_path,
    outgoing_link_hash,
    build_version
  }
```

Processing:

```text
discover page
    ↓
conditional fetch / local stat
    ↓
unchanged?
    ├── yes → reuse previous artifact and link metadata
    └── no  → parse → extract → serialize → validate
```

When link structure changes, enqueue newly discovered in-scope targets.

Use atomic publication:

```text
write temp artifact
→ validate
→ fsync/close as required
→ atomic rename
```

A failed page conversion must not overwrite the last known good output.

---

# 20. Concurrency Model

For network crawling, use bounded asynchronous I/O.

Components:

```text
frontier queue
fetch semaphore
per-host limiter
parser worker pool
serializer workers
bounded result queue
```

Do not create one unbounded task per URL.

For 90K pages, that produces avoidable task-memory pressure and burst load.

Recommended abstract scheduler:

```text
while frontier or inflight:
    admit up to concurrency budget
    fetch
    parse/extract
    persist result
    discover links
    enqueue unseen accepted links
```

CPU-heavy parsing/fingerprinting can be isolated from the event loop through worker threads/processes when profiling proves necessary.

---

# 21. Complexity Model

Let:

- `P` = number of pages;
- `B` = total downloaded bytes;
- `N` = total parsed DOM nodes;
- `E` = total accepted hyperlinks;
- `M` = total media elements.

With hash-based canonical URL membership and linear DOM traversal:

```text
Discovery membership:     expected O(E)
Network byte processing:  O(B)
DOM traversal:            O(N)
Media extraction:         O(M)
Link graph storage:       O(P + E)
Serialization:            O(output bytes)
```

Overall CPU-side work is approximately linear in the captured site size:

```text
O(B + N + E + M)
```

excluding browser execution, network latency, compression cost, and optional near-duplicate indexing.

Critical anti-patterns:

```text
all-pairs URL similarity         O(P²)
all-pairs page similarity        O(P²)
repeated whole-DOM XPath scans   potentially superlinear
browser rendering every page     high constant CPU/RAM cost
unbounded async task creation     O(P) live task memory
```

---

# 22. Memory Model

Never retain the entire 90K-page site DOMs in memory.

Pipeline each page independently:

```text
fetch bytes
→ parse page
→ PageIR
→ serialize
→ persist
→ release DOM/PageIR
```

Keep only compact global state:

- URL visited set;
- frontier;
- manifest;
- link graph/index;
- duplicate fingerprints;
- counters.

For very large sites, move visited/frontier/manifest state to an embedded or external persistent key-value/relational store rather than depending on an ever-growing Python process heap.

This storage choice is an implementation concern, not an llms.txt requirement.

---

# 23. Validation and “No Silent Loss” Gate

For every page compute counts before and after extraction.

Example:

```text
captured_content_nodes
=
normalized_nodes
+ media_referenced_nodes
+ raw_preserved_nodes
+ rejected_nodes
```

Require:

```text
captured_content_nodes == accounted_nodes
```

and:

```text
silent_drop_count == 0
```

Additional checks:

- H1–H6 count parity;
- list count parity;
- anchor count parity, excluding explicitly configured non-content links;
- image/audio/video count parity;
- table count parity;
- MathML/equation count parity;
- raw unknown-tag coverage;
- deterministic output hash across repeated builds;
- relative-link resolvability;
- output-path collision detection.

---

# 24. Build/Deploy Checkpoint

The generator becomes a hard gate:

```text
site change
    ↓
LLM-doc generation
    ↓
schema + fidelity validation
    ↓
link validation
    ↓
determinism/incremental checks
    ↓
PASS?
 ├── no  → fail build
 └── yes → publish website + llms.txt + docs
```

Minimum failure conditions:

- unaccounted content-bearing node;
- duplicate canonical page identity;
- output path collision;
- invalid `llms.txt` structure;
- broken mandatory Markdown target;
- serialization exception;
- nondeterministic regeneration beyond explicitly volatile fields.

---

# 25. Agent Integration

The generated documents become the website-specific source corpus.

Recommended logical adapter:

```text
Agent query
   ↓
inspect/search llms.txt
   ↓
select relevant Markdown pages
   ↓
retrieve page documents
   ↓
optional section/block-level ranking
   ↓
answer with page provenance
```

The module should expose machine metadata to the downstream agent:

```python
Document(
    text=markdown,
    metadata={
        "page_id": ...,
        "source_url": ...,
        "canonical_url": ...,
        "title": ...,
        "heading_path": ...,
        "region_role": ...,
        "content_hash": ...,
    }
)
```

Do not hard-wire a specific agent framework into the core extraction package.

Provide adapters at the boundary.

---

# 26. AEO-Oriented Design Without Corrupting Source Fidelity

AEO optimization should be layered **after** source-faithful extraction.

Correct separation:

```text
Captured source
     ↓
Fidelity PageIR
     ↓
Faithful Markdown
     ↓
Agent indexing/ranking transformations
```

Not:

```text
Captured source
     ↓
“SEO cleanup”
     ↓
irreversible content deletion
```

Agent retrieval can later assign region weights:

```text
main/article > heading/context > table/code > nav > footer/template
```

while still retaining the complete captured representation.

This enables AEO without conflating ranking preference with source extraction.

---

# 27. Algorithm Selection Matrix

| Problem | Selected Method | Why Selected | Rejected Default |
|---|---|---|---|
| URL traversal | Bounded priority-aware BFS | Scales, preserves breadth/hierarchy, queue-friendly | recursive DFS as primary scheduler |
| Visited detection | Canonical URL hash set/index | Expected O(1) membership | list scan O(P) |
| DOM traversal | Iterative preorder single pass | O(N), deterministic, stack-safe | repeated global selectors |
| HTML extraction | Semantic dispatch + generic fallback | Known semantics + future-tag robustness | finite allow-list dropping unknowns |
| Boilerplate | Preserve + region label + template fingerprint | Meets fidelity requirement | readability deletion |
| Exact duplicates | Cryptographic content hash | deterministic O(L) | pairwise compare |
| Near duplicates | Fingerprint + indexed candidate generation | avoids O(P²) | all-pairs fuzzy matching |
| Regex | bounded normalization/fuzzy pattern rules | correct scope for regex | regex HTML parser / semantic search |
| Link graph | adjacency list | O(V+E) sparse representation | adjacency matrix O(V²) |
| Fetching | async pooled HTTP; browser fallback | throughput with bounded resources | browser-first crawling |
| Rebuild | content/structure hashes + conditional fetch | incremental and deterministic | full rebuild every deploy |
| Publication | temp + validate + atomic rename | failure-safe | overwrite-in-place |
| Unknown tags | generic structured extension/raw fallback | no silent loss | drop unknown tag |
| Agent surface | concise llms.txt + detailed Markdown | aligns with llms.txt intent | one massive context file |

---

# 28. POC Execution Plan — 10 URLs

## Phase P0 — Configuration

Input:

```yaml
seed_urls:
  - URL_1
  - ...
  - URL_10
recursive: false
browser_fallback: true
preserve_boilerplate: true
fail_on_silent_drop: true
```

## Phase P1 — Acquire

For each URL:

```text
canonicalize
→ fetch
→ record fetch metadata
→ classify content type
```

## Phase P2 — Parse

```text
HTML bytes
→ parser
→ DOM
→ metadata extraction
```

## Phase P3 — Extract

```text
single-pass DOM traversal
→ PageIR
→ node loss-accounting
→ outgoing links
→ media records
```

## Phase P4 — Normalize

```text
URL normalization
text normalization
template fingerprinting
content hashing
structure hashing
```

Normalization MUST NOT rewrite the underlying semantic text beyond configured deterministic rules.

## Phase P5 — Serialize

```text
PageIR
→ page-level Markdown
→ deterministic recursive path
```

## Phase P6 — Generate maps

```text
all PageIR link edges
→ link-map
```

## Phase P7 — Generate llms.txt

Use the organized page/component hierarchy to create concise H2 resource groups and links to generated Markdown pages.

## Phase P8 — Validate

Run:

- account completeness;
- Markdown parse/sanity;
- output-path uniqueness;
- link target checks;
- repeated-build determinism;
- llms.txt format checks.

## Phase P9 — Publish POC output

```text
dist/
├── llms.txt
├── link-map.json
└── docs/
    ├── ...
    └── ...
```

---

# 29. Scale-Out Plan — 80K–90K URLs

The POC implementation must avoid architectural choices that need replacement at scale.

Required from day one:

1. iterative traversal;
2. canonical visited index;
3. bounded queues;
4. async network I/O;
5. connection reuse;
6. per-host politeness/rate controls;
7. page-streaming processing;
8. persistent manifest;
9. content hashes;
10. incremental rebuild;
11. browser fallback, not browser-first;
12. O(V+E) link graph;
13. indexed duplicate detection;
14. atomic writes;
15. resumable crawl state;
16. structured diagnostics and counters.

At 90K pages, the dominant wall-clock term is generally network/render latency, not the O(N) DOM walk. Optimization effort should therefore target:

```text
browser avoidance
connection reuse
conditional fetch
incremental rebuild
bounded parallelism
parse efficiency
write batching
```

before micro-optimizing string operations.

---

# 30. Recommended CLI Contract

```bash
llmstxt-build \
  --config llmstxt-builder.yaml \
  --output dist/
```

Subcommands:

```bash
llmstxt-build crawl
llmstxt-build build
llmstxt-build validate
llmstxt-build diff
llmstxt-build inspect <url>
```

`inspect` is essential for debugging extraction fidelity at node level.

---

# 31. Configuration Contract

```yaml
input:
  mode: urls
  seeds: []
  recursive: false

scope:
  allowed_hosts: []
  allowed_paths: []
  max_depth: null
  max_pages: 100000

fetch:
  concurrency: 32
  per_host_concurrency: 8
  timeout_seconds: 30
  browser_fallback: auto
  conditional_requests: true

extract:
  preserve_boilerplate: true
  preserve_unknown_tags: true
  preserve_raw_fallback: true
  structured_data: true
  media_metadata: true

normalize:
  regex_rules: []
  query_parameter_policy: explicit
  trailing_slash_policy: canonical

output:
  root: dist
  docs_dir: docs
  llms_txt: llms.txt
  link_map: link-map.json

validation:
  fail_on_silent_drop: true
  fail_on_broken_internal_link: true
  deterministic: true
```

Concurrency values are deployment/profile parameters, not hard-coded truths.

---

# 32. Observability

Emit per-run metrics:

```text
pages_discovered
pages_fetched
pages_reused
pages_rendered_browser
pages_failed
bytes_downloaded
dom_nodes_captured
nodes_normalized
nodes_media_referenced
nodes_raw_preserved
nodes_rejected
silent_drop_count
links_discovered
unique_links
duplicate_pages
near_duplicate_candidates
markdown_bytes_written
fetch_latency
parse_latency
extract_latency
serialize_latency
end_to_end_page_latency
```

Critical metric:

```text
silent_drop_count = 0
```

---

# 33. Test Strategy

## Unit

- URL normalization;
- path mapping;
- each semantic node family;
- custom elements;
- malformed HTML;
- nested lists;
- rowspan/colspan;
- MathML;
- image/srcset/picture;
- audio/video/source/track;
- iframe;
- JSON-LD;
- heading levels;
- Unicode;
- escaped Markdown;
- raw fallback.

## Golden corpus

Maintain deterministic HTML fixtures with expected Markdown artifacts.

## Differential

For every fixture/page:

```text
captured semantic inventory
vs
serialized semantic inventory
```

## Property tests

Generate arbitrary nested DOM trees and assert:

```text
all content-bearing nodes accounted
```

## Scale tests

Synthetic site:

```text
10
1K
10K
100K
```

pages.

Measure:

```text
throughput
peak RSS
queue depth
cache hit rate
browser fallback rate
output determinism
```

---

# 34. Acceptance Criteria for the POC

The 10-URL POC is accepted only when:

1. all 10 input URLs have deterministic canonical identities;
2. all successfully captured pages produce `.md`;
3. the docs tree mirrors the chosen URL-path policy;
4. H1–H6 are preserved;
5. paragraphs and inline formatting are preserved;
6. ordered/unordered/nested lists are preserved;
7. links and targets are preserved;
8. tables are preserved without semantic flattening;
9. code blocks are preserved;
10. equations are preserved through LaTeX/MathML/text/raw fallback;
11. image/audio/video elements are represented with explicit media metadata;
12. unknown/custom tags cannot disappear silently;
13. boilerplate regions are retained and labeled;
14. link maps are generated;
15. `llms.txt` links to the generated LLM-friendly documents;
16. a second unchanged run produces identical content artifacts except explicitly volatile metadata;
17. validator reports `silent_drop_count = 0`;
18. an agent can navigate from `llms.txt` to the required page Markdown and answer a test question with source provenance.

---

# 35. Explicit Non-Goals for the Core Module

Not part of the extraction core:

- embedding model selection;
- vector database selection;
- LLM selection;
- agent framework selection;
- answer-generation model tuning;
- search-engine ranking guarantees;
- AEO ranking guarantees;
- CI/CD vendor choice;
- cloud provider choice.

These should remain adapters/integration layers.

---

# 36. Principal Engineering Decision

The custom module should be implemented around this invariant:

```text
HTML/rendered page
    ↓
capture
    ↓
PageIR with provenance + node accounting
    ↓
deterministic Markdown serializer
    ↓
validation
```

—not around a monolithic “HTML-to-Markdown” function.

The main differentiator is therefore not the automation script itself. It is the **loss-accounted, generic, deterministic content compiler** between a webpage and an LLM-consumable Markdown corpus.

That compiler is what allows the same architecture to remain valid when moving from 10 POC URLs to tens of thousands of recursively discovered pages.

---

# 37. Final Target Pipeline

```text
                 ┌─────────────────────────┐
                 │  URL / Local Site Input │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Canonicalization/Scope  │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Bounded Crawl Frontier  │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ HTTP / Local / Browser  │
                 │       Acquisition       │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ DOM Parse + Metadata    │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Single-Pass Extraction  │
                 │ + Generic Tag Fallback  │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ PageIR + Provenance +   │
                 │ Loss Accounting         │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Hash / Fingerprint /    │
                 │ Link Graph / Incremental│
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Deterministic Markdown  │
                 │ + Media Extension Tags  │
                 └────────────┬────────────┘
                              ↓
          ┌───────────────────┴───────────────────┐
          ↓                                       ↓
┌──────────────────────┐               ┌──────────────────────┐
│ Recursive docs/*.md  │               │ llms.txt + link map  │
└──────────┬───────────┘               └──────────┬───────────┘
           └──────────────────┬───────────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Fidelity + Link + Build │
                 │      Validation Gate    │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Build / Deploy Publish  │
                 └────────────┬────────────┘
                              ↓
                 ┌─────────────────────────┐
                 │ Agent / AEO Retrieval   │
                 └─────────────────────────┘
```

---

# 38. Brutal-Truth Summary

1. `llms.txt` is an index/navigation convention, not a crawler or lossless-web serialization specification.
2. Pure Markdown cannot guarantee literal zero loss for arbitrary dynamic webpages.
3. The correct enforceable requirement is **zero silent loss over captured content**, backed by node-level accounting and raw fallback.
4. Regex is useful for bounded textual/pattern normalization; it is not the primary HTML parser or semantic similarity engine.
5. A single-pass DOM walk plus a typed PageIR gives linear extraction complexity and makes correctness testable.
6. Boilerplate should be preserved if fidelity is the requirement; ranking/weighting should happen downstream.
7. Browser rendering must be fallback-only at 80K–90K-page scale.
8. All-pairs fuzzy comparison is computationally unacceptable; use hashes/fingerprints and indexed candidate generation.
9. The site graph must use adjacency-list semantics, not an O(V²) matrix.
10. Incremental builds, persistent manifests, conditional fetch, bounded concurrency, and atomic publication are required if this is intended to survive beyond a 10-URL demo.
11. The core product is not “an automation script.” It is a deterministic **web-content-to-agent-document compiler** with provenance, preservation states, and validation.
