# Monitoring and Q2 reporting

## The framing rule

Report against the **four business-value outcomes**, not against file existence.
"llms.txt is live on 6 properties" is an activity update; it says nothing about
whether the initiative worked.

1. **AI discovery** — do AI systems find Wiley resources at all?
2. **Resource selection** — when they do, do they pick the *right, current,
   authoritative* one rather than an outdated or duplicate page?
3. **Citation** — does Wiley get named and linked in the answer?
4. **AI-referred traffic and conversion** — does any of it reach Wiley properties
   and do anything?

Each metric below is filed under the outcome it evidences. If a proposed metric
does not map to one of the four, it is telemetry, not reporting.

## Technical health metrics

These are hygiene. They gate everything else — an inaccurate file makes the
outcome metrics meaningless — but they are not the story.

| Metric | Target | Source |
|---|---|---|
| Properties with a live, verified llms.txt | Per Q2 plan | Direct fetch (`validation-testing.md`) |
| llms.txt returning 200 on the custom domain | 100% | Direct fetch |
| Links in file returning 200 | 100% | Per-URL fetch |
| Links pointing at canonical, current pages | 100% | Inventory review |
| Days since last verification, per property | Within the agreed cadence | Inventory `last_verified` |
| Properties with a **named** owner | 100% | RACI (`content-governance.md`) |
| Releases where the llms.txt checklist ran | 100% | Publish workflow |

## AI / AEO outcome metrics

### Where Webflow already provides this (Enterprise)

Check Webflow's native tooling before building parallel measurement. Per Webflow's
documentation, **AEO analytics** in Webflow Analyze already covers a meaningful
slice:

- **Prompt Insights** runs prompts you configure through **ChatGPT, Claude and
  Gemini**, and measures whether the organisation was mentioned and **which domains
  the response cited** → outcomes 1, 2 and 3.
- The **Human visitors by source** card shows **AI-referred**, organic and direct
  visitors side by side → outcome 4.
- **LLM bot data** shows AI crawler activity → outcome 1.

Availability, per Webflow: AEO analytics comes with the latest version of Analyze
for Enterprise; AEO agents are available on Enterprise **Site** plans. AEO analytics
does **not** consume Webflow AI credits; **AEO agents do**. Confirm plan tier per
property — do not assume Enterprise across the estate. Details and sources are in
`webflow-implementation.md`.

### Metric set

| Outcome | Metric | How |
|---|---|---|
| 1. Discovery | AI/LLM bot requests to the property | Server or Webflow analytics |
| 1. Discovery | Requests for `/llms.txt` itself | Same |
| 2. Selection | Share of prompts where the **correct Tier 1** resource is the one surfaced | Prompt Insights, or a manual prompt panel |
| 2. Selection | Instances of an **outdated or duplicate** Wiley page being surfaced instead | Same — track these as defects with a fix action |
| 3. Citation | Share of tested prompts mentioning Wiley | Prompt Insights |
| 3. Citation | Share citing a **Wiley domain** as a source | Prompt Insights |
| 4. Traffic | AI-referred visitors | Analytics, AI-referred source |
| 4. Traffic | Behaviour of those visitors vs. organic | Analytics |

Where Prompt Insights is unavailable, run a fixed panel of prompts manually on a
schedule. The panel must be **stable across periods** — changing the questions
between reports destroys comparability, which is the only thing that makes these
numbers useful.

## Cadence

| Activity | Frequency |
|---|---|
| llms.txt reachability + link check | Per release, and on a standing schedule between releases |
| Full inventory re-verification | Quarterly, and on any significant IA change |
| Prompt panel / Prompt Insights review | Monthly |
| AI-referred traffic review | Monthly |
| Q2 status report | Per the programme's reporting cycle |

Link rot arrives from the far end too, so the standing schedule matters even when
no release touched the file.

## Q2 status report structure

```
1. Outcome summary
   One line per business outcome: direction of travel and the number behind it.
   Not a list of completed tasks.

2. Coverage
   Properties in scope; live and verified; in progress; not started.
   Platform per property, and whether it is Webflow-hosted.

3. Technical health
   The hygiene table. Exceptions called out by name and owner.

4. AI visibility
   Discovery, selection, citation. Period-over-period against a stable
   prompt panel. Selection defects (outdated/duplicate surfaced) listed
   explicitly — they are the most actionable finding in the report.

5. Traffic and conversion
   AI-referred visitors and what they did.

6. Risks and gaps
   Unverified items still unverified, and why. Stale properties.
   Content-rights wording not yet approved by Legal. Anything blocked on
   Platform/DNS for a post-Q2 phase.

7. Next period
   Specific, owned, dated.
```

### Reporting honesty rules

- **Unverified is a status, not an omission.** If a domain returned 403 to
  automated checks, the report says "unverified — automated check blocked," not
  "no file" and not "live."
- **Do not report a bash network failure as a site outage.** See
  `validation-testing.md`.
- **Do not present indexation as verification.**
- Separate *shipped* from *working*. A live file with no movement on outcomes 2–4
  is a finding worth surfacing, not a number to bury.

## Deliverable format

For an inline answer, follow the structure above directly. If a file is wanted,
this maps well onto the **docx** skill (status memo) or the **xlsx** skill
(inventory tracker / metrics workbook, starting from
`assets/content-inventory-template.csv`). Check those skills' own guidance before
building a document from scratch.
