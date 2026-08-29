# The llms.txt specification

Source: <https://llmstxt.org/>, verified by direct fetch. Quoted wording below is
taken from the specification text itself; anything not in quotation marks is this
file's summary and should be checked against the spec before being relied on in a
customer-facing document.

## What the file is for

llms.txt is a **discovery and navigation layer**, not a permissions mechanism and
not a content store. The spec positions it against the two files people usually
confuse it with:

- **robots.txt** governs crawling. llms.txt does not: "llms.txt information is
  instead used on demand, when an agent needs information about a topic while
  assisting a user."
- **sitemap.xml** enumerates indexable pages. The spec notes a sitemap "won't
  include LLM-readable versions of pages," won't include external URLs, and won't
  stay small enough for a context window — which is why it is not a substitute.

The practical consequence for Wiley: publishing llms.txt changes what an agent can
*find and choose*, not what it is *allowed to do*. See the content-rights rule in
`content-governance.md`.

## Required file structure, in order

The spec is explicit that order matters. "A file following the spec contains the
following sections as markdown, in the specific order:"

1. "An optional byte-order mark (BOM)"
2. "An H1 with the name of the project or site. **This is the only required
   section**"
3. "A blockquote with a short summary of the project, containing key information
   necessary for understanding the rest of the file"
4. "Zero or more markdown sections (e.g. paragraphs, lists, etc) of any type
   except headings, containing more detailed information about the project and how
   to interpret the provided files"
5. "Zero or more markdown sections delimited by H2 headers, containing 'file
   lists' of URLs where further detail is available"

Only the H1 is mandatory. Everything else is optional — but a file with only an H1
gives an agent nothing to act on, so for Wiley purposes treat the H1, the
blockquote, and at least one H2 link section as the working minimum.

### Link list item format

Each entry in a file list requires "a markdown hyperlink `[name](url)`, then
optionally a `:` and notes about the file."

```markdown
## Section name

- [Resource name](https://example.com/resource): Short description of what an
  agent will find here and when it is the right choice.
```

The description is optional in the spec but is the single highest-value field for
resource *selection*, which is the second of Wiley's four business outcomes. Write
it as "what is here and when to pick it," not as marketing copy.

### The "Optional" section

"The 'Optional' section is used, by convention, for secondary information: links an
agent can skip when a shorter context is needed."

This is a reserved, load-bearing section name. Anything an agent can safely drop
under context pressure — legal boilerplate, archives, secondary corporate pages —
belongs here rather than in a topical section.

## Markdown versions of pages

The spec asks sites to "provide a clean markdown version of those pages at the same
URL as the original page, either with `.md` appended (`page.html.md`) or with the
extension replaced by `.md` (`page.md`)."

**This is the part Webflow's native llms.txt feature does not do.** Read
`webflow-implementation.md` before promising Markdown twins on a Webflow-hosted
property.

## Link relations

The spec defines two "standard link relations":

- `rel="alternate" type="text/markdown"` — "points to the markdown version of a
  page"
- `rel="describedby"` — "points to the llms.txt file that covers it"

Both are page-level signals, served either as HTML `<link>` elements or as HTTP
`Link` headers. Webflow supports neither natively as part of the llms.txt feature;
see `webflow-implementation.md` for what is actually achievable and at what cost.

## Scoping and precedence

"A file covers the URLs under its path, and where more than one file applies,
agents should use the most specific one."

So a file at `/products/llms.txt` takes precedence over the root `/llms.txt` for
URLs under `/products/`. Two consequences for Wiley:

1. Scoped files are the mechanism for giving a large property section-specific
   context without bloating the root file.
2. A scoped file is only real if it is actually served at that path. **Never assert
   one exists without a direct HTTP check** — this is the specific failure mode the
   governance rules call out by name.

## Checklist for a conforming file

- [ ] H1 present, and it is the first content in the file
- [ ] Blockquote summary immediately after the H1
- [ ] No headings inside the free-prose section (H2 starts the link lists)
- [ ] Every list item is a real `[name](url)` markdown hyperlink
- [ ] Descriptions say what the resource is and when to choose it
- [ ] Secondary material is under an `## Optional` heading
- [ ] Every URL has been fetched and returns 200 (see `validation-testing.md`)
- [ ] Content-rights language is present and explicit (see `content-governance.md`)
