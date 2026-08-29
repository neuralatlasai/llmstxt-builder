# Webflow: what is actually supported today

Every fact in this file was verified against Webflow's own product documentation by
search, not recalled from general knowledge. Webflow ships in this area quickly —
**re-verify before relying on any of it in a plan that will be executed weeks
later**, and update the "verified" date below when you do.

**Verified:** August 2026, against Webflow Help Center, Webflow Updates and Webflow
University. Sources are listed at the bottom of this file.

## 1. Native llms.txt upload — the default Q2 path

Webflow has a first-party llms.txt feature. Use it. It is the fastest, most
reliable route to a live file and requires no custom code, no CDN and no Platform
team involvement.

**Steps:**

1. Open **Site settings → SEO → LLMs.txt**
2. Click **Upload file**
3. Choose the `llms.txt` file — it "must be UTF-8 encoded and under 100 KB"
4. Click **Save changes**
5. **Publish the site.** The file is not live until publish.

After publishing, the file is served at `https://<your-domain>/llms.txt`.

**Constraints that change how you plan:**

| Constraint | Consequence for Wiley |
|---|---|
| UTF-8, under 100 KB | Ample for a curated index; it is a real ceiling only if someone tries to dump the whole site in. Curation is required anyway. |
| Upload only — no in-place editor | Every change is "edit locally, re-upload, re-publish." Keep the source file in version control, not only in Webflow. |
| **Not published to the `.webflow.io` staging domain** | You cannot validate the live file on staging. Verification happens against the published custom domain only. |
| Webflow keeps the file from being indexed by search engines | Expected behaviour, not a misconfiguration. Do not "fix" it. |
| Nothing regenerates it when CMS content changes | This is the single most important operational fact. See section 4. |

## 2. What Webflow does *not* do — the gap vs. the full spec

The spec (see `llms-txt-spec.md`) asks for Markdown twins and two link relations.
The native llms.txt feature provides neither.

Webflow's stated position: although the spec proposes `.html.md` variants for each
page, Webflow's llms.txt implementation "is intentionally scoped to the llms.txt
file itself," and "a well-structured HTML page linked from llms.txt should be
sufficient for LLMs today."

**Read that as permission, not as a shortfall.** For Wiley's Webflow-hosted
marketing and corporate pages, linking llms.txt straight at clean HTML pages is a
legitimate Q2 deliverable. Do not hold the Q2 file hostage to twin generation.

Also absent: any general-purpose way to set arbitrary HTTP response headers, so
`rel="alternate"` and `rel="describedby"` **as Link headers** are not achievable
through Webflow's own settings.

## 3. Routes to fuller spec parity — later phase, not Q2 blockers

Three options exist, in increasing order of cost. All of them need someone beyond
the SEO team.

**(a) HTML `<link>` tags via Custom Code.** Webflow supports custom code injection
in `<head>`. This can express `rel="alternate"` / `rel="describedby"` as HTML
elements rather than HTTP headers, which satisfies the spec's intent for agents
that parse HTML. It does not create the Markdown files those relations would point
at, so on its own it is only half a solution.

**(b) Webflow's Markdown for AI agents (Enterprise).** Webflow now offers automatic
HTML-to-Markdown conversion for LLM requests, powered by Cloudflare. Per Webflow's
documentation it requires **all three** of:

- a **custom domain**,
- the site **migrated to Webflow's Cloudflare infrastructure**, and
- an **Enterprise Workspace plan**.

Where those hold, this is the closest thing to native Markdown-twin behaviour and
should be evaluated before anyone builds a bespoke edge layer. Confirm Wiley's plan
tier and hosting arrangement per property before assuming availability — do not
assume Enterprise across the estate.

**(c) A CDN / edge layer in front of the custom domain.** Full control over headers
and Markdown generation, and correspondingly the largest change: it needs the
Platform/DNS team, a deployment story and its own monitoring. Justify it against
Q2's goals before proposing it.

## 4. The maintenance problem, and the release checklist

The native upload is **manual and disconnected from content**. Nothing in Webflow
regenerates llms.txt when a page is edited, a CMS item is added, or a URL changes.
A file that was accurate at upload silently decays from the first content change
onward.

Because the platform will not solve this, the process has to. Fold these into the
existing Webflow publish workflow rather than tracking them separately:

**Before publish**

- [ ] Did this release add, remove, retitle or move any page listed in llms.txt?
- [ ] Did it add a page that meets the Tier 1/2 inclusion bar in
      `content-governance.md`?
- [ ] If either is yes: update the source llms.txt, re-upload, and re-verify.

**After publish**

- [ ] Fetch `https://<custom-domain>/llms.txt` and confirm 200 plus the expected
      content (see `validation-testing.md`)
- [ ] Spot-check that every URL changed in this release still resolves

**Standing**

- [ ] A **named owner per Webflow property** — not "the SEO team." The ownership
      model is in `content-governance.md`.
- [ ] A scheduled full re-validation even when no release touched the file, because
      link rot arrives from the other end too.

## 5. Where Webflow's native AEO tooling fits

Webflow AEO is available to Enterprise customers and has two halves:

- **AEO analytics** — the measurement layer inside Webflow Analyze, bringing
  together visibility, citation, LLM-bot and AI-referred visitor data. It includes
  *Prompt Insights*, which runs configured prompts through ChatGPT, Claude and
  Gemini and measures whether the organisation is mentioned and which domains the
  response cited, and a *Human visitors by source* card showing AI-referred,
  organic and direct visitors side by side.
- **AEO agents** — scan the site and surface prioritised recommendations, grouped
  into "Quick wins" and "More recommendations."

Access, per Webflow: all Enterprise **Site** plan customers get AEO agents; AEO
analytics comes with the latest version of Analyze for Enterprise. AEO analytics
does not consume Webflow AI credits; **AEO agents do** consume credits when run.

**Why this matters for reporting:** Prompt Insights and the AI-referred visitor
card already cover part of the metric set in `monitoring-reporting.md` for
Enterprise properties. Check what Webflow gives you before building parallel
measurement. Conversely, AEO agents' recommendations are an **input to review**,
not a publishing decision — the approved inventory remains the source of truth for
what goes in llms.txt.

## Sources

- Upload an llms.txt file to your site — Webflow Help Center:
  <https://help.webflow.com/hc/en-us/articles/43240104183315-Upload-an-llms-txt-file-to-your-site>
- Upload an llms.txt file for your site — Webflow Updates:
  <https://webflow.com/updates/introducing-llmstxt>
- Understanding llms.txt limitations and alternatives — Webflow Blog:
  <https://webflow.com/blog/llms-txt>
- Markdown for AI agents — Webflow Help Center:
  <https://help.webflow.com/hc/en-us/articles/50435871026195-Markdown-for-AI-agents>
- Webflow AEO overview — Webflow Help Center:
  <https://help.webflow.com/hc/en-us/articles/51703818404243-Webflow-AEO-overview>
- AEO analytics overview — Webflow Help Center:
  <https://help.webflow.com/hc/en-us/articles/51704299506195-AEO-analytics-overview>
- AEO agents overview — Webflow Help Center:
  <https://help.webflow.com/hc/en-us/articles/51704193319955-AEO-agents-overview>
