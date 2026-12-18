# Design: live tools, guardrails and grounded explanations

This document describes the current design: what the assistant does, the rules each part keeps, and the decisions the team still owns. The history of how it got here (drafts, review rounds and their findings) is in the Git history, not here. Code comments that cite "section N" refer to the sections below.

## 1. Goal and invariants

The assistant answers questions about federal spending on two programs, the Drinking Water State Revolving Fund (DWSRF, 66.468) and the Clean Water State Revolving Fund (CWSRF, 66.458): from a verified local extract where it covers the question, and otherwise from the USAspending API through our own tools. It stays on topic, resists abuse, and can explain a result using curated EPA pages.

These must stay true:

1. **Code writes every figure, and every sentence that states one.** The model interprets the question, and chooses which clarification to ask or which facts and excerpts are relevant. Python renders the answer (program, measure, geography, period, amount, direction and citation together; section 5) and every clarifying question (section 5.1). For a "why" or "explain" request the model may also write a short, labelled interpretation, which may contain no figure and is checked before it is shown (section 8).
2. **The answer, chart, citations and reopened report all describe the same spending.** All of them are built from the same saved observations, never recomputed from the local file by year (section 3).
3. **An answer matches the question's full scope or is not given.** Program, measure, period, geography and every other requested filter must match before evidence is accepted, and before any fallback (section 4). A narrower question never gets a broader total. A plan that contradicts the question is rejected before any spending tool runs.
4. **"Verified" is reserved for the checked DWSRF extract.** Live figures carry a cross-check status instead (section 6).
5. **Lovable keeps one connection, to FastAPI.** Our MCP server sits behind FastAPI (section 7).

## 2. Data sources

Government APIs and `.gov` websites only: no open web search, no provider web search, no `.mil`.

- **The verified extract** (`data/`): DWSRF obligations for FY2022 and FY2023 from a dated USAspending bulk download, re-summed and matched to USAspending's own aggregate (README, "How these were verified").
- **USAspending API** (`api.usaspending.gov`, no key): obligations by program, period and recipient location through `/api/v2/search/spending_over_time/`.
- **Curated `.gov` pages** (`govtools/sources.json`): context for explanations only, never figures (section 8). Three EPA pages today.

## 3. The report contract

- **Every report has a `report_kind`**: `"extract"` or `"live"`. Older saved reports without the field are read as `"extract"`.
- **Extract reports** keep their original shape (`years`, `chart`, `citations`, the year-detail route). The extract-hash check (`source_current`) and the year-detail route apply only to them.
- **Live reports** add:
  - `observations`: one per value, each with its full scope (section 4), `observation_id` (`O1`, `O2`), `amount` (exact string), `amount_display`, `source_label`, `citation_id` and `check` (section 6).
  - `citations`: one per saved request, each with `citation_id` (`C1`, `C2`) and `detail_path` `/api/reports/{report_id}/citations/{citation_id}`.
  - `chart`: optional, built only from `observations`. Each bar carries its `observation_id`, so a bar opens its own citation, never one found by year.
  - `answer`: Python-rendered text whose markers name citation IDs.
- **Evidence is saved with the report** in the SQLite `evidence` table (`report_id`, `citation_id`, `endpoint`, `request_body`, `retrieved_at_utc`, `response_sha256`, `response`). A link to a POST endpoint cannot reproduce a request, so the saved request body is the citation. `replayed` marks a response that came from a recording.
- **The citation detail route** checks ownership (another account gets 404), reads SQLite only and never calls the network, so a reopened report shows exactly what the answer used.
- The fields and examples Adam builds against are in `docs/API_FOR_LOVABLE.md`, and tests check its JSON examples against the code.

## 4. Requested scope and safe fallback

- **One scope schema everywhere** (`govtools/scope.py`): the interpreted question, every tool request and every saved observation use the same fields, so they compare field by field:
  - `program` (Assistance Listing numbers and name), `agency`, `measure` (obligations only), `period` (`fiscal_year`, optional `quarter` or `month`), `geography` (`basis`: `recipient_location`, `place_of_performance` or `national`; `states`: postal codes) and `other_filters`.
  - The offline interpreter fills the same fields. `check_plan` adds anything explicit in the question that the model left out.
- **Contradictions are checked as well as omissions.** Before retrieval, code compares the model's plan with what the question states explicitly (measure, program, year basis, places, periods). On a conflict it declines or asks for clarification, and no spending tool runs.
- **Dimensions an observation cannot represent are declined** (months or quarters from an annual tool, a recipient filter, outlays) rather than answered with a broader total.
- **The matcher** recognises lowercase postal codes in context ("in ca") without false positives on ordinary words ("in", "or", "me"), quarters, months and named recipients. "In me" may be Maine, so it gets a clarifying question.
- **The operation is recorded before retrieval** as `request_plan`: `values`, `compare_places` (two places, same period), `compare_years` (two periods, same place) or `combined` (one total over several states), with `required_scopes`, one full scope per cell and exactly one period per scope.
  - `check_plan` reads the operation from the question's shape (`find_operation`): two places in one year are `compare_places` and two years for one place are `compare_years`, with or without the word "compare"; `combined` only when the question asks for one.
  - When the question gives a complete pair, `values`, `compare_places` and `compare_years` need the same observations, so a model plan that differs among them takes the question's reading, recorded in `added_from_question`, and is answered.
  - A disagreement involving `combined` changes the data fetched, so it stays a conflict. A comparison the question does not complete ("Were DWSRF obligations higher in FY2023?", or a plan comparing one year or place) gets the `incomplete_comparison` question before anything is fetched.
  - Separate state figures follow the order the question names the states, whatever order the plan lists them in.
- **Evidence is accepted per cell.** `spending_over_time` groups by time only, so a filter with two states returns one combined amount: a comparison makes one request per state, and a combined total makes one request filtered to all of them. Before rendering, code checks that each cell is covered exactly once; a duplicate or missing cell blocks the answer with a reason.
- **Routing.** The verified extract answers exactly what it covers (national, whole-year DWSRF obligations for FY2022–FY2023). Anything else goes to the live tools, which cover FY2008 through the last completed fiscal year. The current, partial year is declined.
- **Failure is whole.** If any request fails or is refused, the report is `unsupported` with a code-written reason and no figures; the other cells are never shown alone. The extract is a fallback only for exactly its own scope.
- **Ambiguous programs** ("water revolving fund") get a clarifying question naming the candidates (section 5.1). One program per question.

## 5. Observations, and sentences written by code

- **Every value is an observation with an ID** and its full scope. One request can produce several observations.
- **Python writes each sentence** from a template, for example "Federal obligations for the DWSRF (66.468) to recipients in California were $313,116,922.00 in FY2023 [C1]."
- **Comparisons are rejected** unless the two observations share program, measure, geography basis and filters and differ only in the dimension compared. Python computes and writes the direction:
  - Over time: "rose", "fell" or "was unchanged", with the dollar change, and a percentage only when the starting amount is above zero. A real zero is an observation; a missing result is a missing cell.
  - Between places: "higher", "lower" or "equal", with the difference. Never "rose" or "fell".
- **Extract answers** use placeholders (`{fact:FY2022}`) that render an amount with its year and citation as one unit, so an amount cannot be detached from its year.

### 5.1 Clarifying questions written by code

The model selects a clarification reason (`ambiguous_program`, `missing_program`, `ambiguous_place`, `unclear_measure`, `unclear_year_basis`, `missing_year`, `incomplete_comparison`, `incomplete_combination`, `conflict`) and, where relevant, candidate program IDs. It writes no text. `clarification_text` writes the question, with program names and listing numbers from the catalog; candidates outside the catalog are ignored.

## 6. Geography and cross-checks

- **Every request and observation names its geography basis.** A named state with no basis wording is requested by **recipient location**, which matches the extract, and the answer says "to recipients in". "Where the work is performed" uses place of performance, and the answer says so.
- **A cross-check counts only** when both sources use identical filters, transaction level, period and complete coverage:
  - `matched`: the live total agrees with the extract.
  - `mismatch`: the figure is withheld, and the whole report becomes `unsupported` with a specific reason, no chart and no figure in the text. The failed check stays in `observations[].check` and the citation detail.
  - `incomplete`: the figure is shown, and the check is marked incomplete.
  - `not_checked`: the figure is shown with that label (most live figures: the extract covers only DWSRF FY2022–FY2023).
- Breakdowns across all states are not built (section 12).

## 7. Tools and our own MCP server

The tools live in one package, `govtools/`, which holds all source rules and guardrails. It is served by **our own read-only MCP server** (`python -m govtools.mcp_server`, official MCP Python SDK). FastAPI starts it as a stdio subprocess and connects as its client; Lovable never talks to it.

| Tool | Source | Returns |
|---|---|---|
| `get_obligations(scope, citation_id)` | `/api/v2/search/spending_over_time/` | The saved request, retrieval time, SHA-256 and raw response bytes; its text names the scope only, never an amount |
| `get_context(source_id, listing)` | a page from `govtools/sources.json` | Exact excerpts from the page, with the page title, URL and retrieval time (section 8) |

- **Guardrails live in `govtools`, not in the transport** (`http.py`): an exact (method, URL) allowlist, https only, redirects refused, a 20-second timeout, a 1 MB response cap, a 15-minute in-process cache, and no key. The direct path therefore applies the same rules.
- **Three implementations of one interface** (`govtools/tools.py`): `DirectTools` (in-process), `McpTools` (the MCP path) and `FallbackTools`, which uses the direct path only if the MCP server cannot start. A tool's refusal is never retried elsewhere. The client refuses evidence whose bytes do not hash to the reported SHA-256 or whose request body is not the one govtools builds. `GOVTOOLS_MCP=off` uses the direct path.
- **Code calls the tools, not the model.** The plan already fixes every scope, so a model tool call would add a call without adding information. The model's part is the interpretation, checked by `check_plan`. The extract's own retrieval step uses model tool calling over the local file (`get_fiscal_year_totals`, `get_data_caveats`).
- **Recorded responses.** `RecordedTransport` replays `tests/fixtures/usaspending` byte for byte and refuses any request that was not recorded. `GOVTOOLS_REPLAY` points the app at it, so USAspending and EPA need no network; tests always use it. Replay does not affect the model: a fully offline run also needs model use off (`use_model: false`). `scripts/record_usaspending.py` and `scripts/record_context.py` record through the same guardrails.

## 8. Grounded explanations

A researcher can ask why figures are what they are, or ask for them in plain English. The report then carries an optional `explanation`. An answered report can also be explained later with `explain_report_id`, which saves a new report with the same figures, chart and citations; nothing is fetched again from USAspending.

**Request types.** `Interpretation.request_type` is `lookup`, `why`, `explain` or `outcome`. The question's own wording decides when the plan disagrees (outcome first, then why, then explain). A lookup is unchanged and makes no extra call. An outcome question ("Did the funding improve water quality?") gets a code-written reason: obligations are commitments and cannot show results. "Explain this comparison" with nothing selected and no scope gets a code question asking which comparison.

**Scope of a linked request.** Before moderation or any model call, `scope_change` compares the request with the selected report: years, states, program, measure, calendar versus fiscal years, location basis, nationwide versus state figures, combined versus separate figures, quarters, months and other filters. Anything new makes it a new question, refused with a code-written reason. Bounded phrases about a term, the reader or the style ("what an obligation is", "to someone who doesn't know…", "in plain English", "in more detail") are removed first, each on its own, so a data change written after one is still read (`without_style`).

**Premise check** (`premise_check`), on the request's own words after the same style cleanup, for why and explain requests. Code compares the claim with the saved comparison:
- the direction (rise or fall; higher or lower), with the subject told from its baseline ("than", "compared with") for both places and years;
- a negated or two-way claim, a stated size ("doubled", "by 50%", "sharply") and years read backwards ("from FY2023 to FY2022") cannot be checked by code.

A contradicted premise gets a code correction stating the actual comparison; an unclear one gets a code question with an example code can check. Either skips the explanation calls and EPA context retrieval. A new question may already have used a planning call and spending requests to get the figures; a request on a selected report makes no model call. An explain request that names nothing to compare claims nothing to check.

**The explanation step** (`app/explain.py`), after the figures are validated and before saving:
1. **Facts by ID** (`O1`, `1`, `change`). Code writes each chosen fact as a complete sentence with its amount, citation markers (both operands of a comparison) and verification or cross-check status. The model sees labels without amounts.
2. **Context.** Up to 2 curated pages that fit the program and comparison, through `get_context`, within the question's request budget. Pages must be `https`, `.gov`, with the expected title; instruction-like passages are dropped. No URL ever comes from a question, the model or a page.
3. **The writing call** (`EXPLAIN_PROMPT`, structured output): the model chooses facts, up to 3 excerpts, and at most 2 interpretation paragraphs with refs.
4. **Code's checks** (`paragraph_problems`): refs present and chosen; no digit, currency, percent or amount word; no placeholder, marker or link; no claim that the data was verified; another place or program only where a cited excerpt names it; causal wording only hedged ("may have contributed") in a paragraph citing an excerpt, or as fact with an approved passage.
5. **The sentence check** (`check_sentences`, `CHECK_PROMPT`, a second model call). For each paragraph, it sees the sentences, split by code, and only what that paragraph cites. For each sentence it returns a verdict (`supported`, `unsupported` or `contradicted`; "unsupported" when unsure), quotations from the cited material, and whether the sentence states a cause (`none`, `possible` or `asserted`). Code keeps a paragraph only if every sentence has exactly one verdict, every verdict is `supported`, every quotation lies within a single cited source (titles and metadata excluded), a possible factor is quoted from a cited agency excerpt, and a cause stated as fact is quoted from an approved excerpt. If the check fails, every paragraph is dropped.
6. **Code writes the rest.** The `agency` paragraph quotes the chosen excerpts word for word with agency, page and date. The limits say that obligations are commitments and show no results; for a why request, that no approved passage states a cause; and, for either request, that a possible factor shown is not established by the figures.

`cause_supported` is true only for a kept cause backed by a passage a person approved for exactly this program, years, geography, basis and comparison (an `explains` entry in `govtools/sources.json`). None is approved yet. The trace keeps problem codes for rejected paragraphs, never their text. Offline, with the sources off, or when a call or page fails, the explanation keeps the code paragraphs and any excerpts retrieved; the report itself is never lost.

## 9. Limits

- **Model calls:** at most `MAX_MODEL_CALLS_PER_RUN` (25) per question. A lookup uses 1 (live) or 2 (extract: interpret, retrieve); an explanation adds up to 2 (write, check).
- **Daily model runs:** no limit by default. `MODEL_RUNS_PER_DAY` caps the whole project per UTC day; 0 switches the model off. Model use requires an invited account; there is no per-account quota.
- **Government requests:** at most `MAX_TOOL_CALLS_PER_RUN` (6) per question, counting each per-state request and each context page (at most 2). A plan that needs more is declined up front, never answered in part.
- **Questions:** up to 5000 characters.

## 10. Guardrails

| Layer | Guardrail | Abuse it stops |
|---|---|---|
| Input | Cleaning (`clean_question`): NFKC, control, invisible, private-use and unassigned characters removed; length cap | Hidden instructions, words split to evade checks, flooding |
| Input | Topic gate (`on_topic`), by code before the model: a spending or program word, a dollar sign, a year, a state, a listing number or a request to explain a report | Using the assistant as a general chatbot on the project's key |
| Input | OpenAI moderation (free) before every model run; a flagged question is refused and its text not saved; if the check is down, the question is answered offline | Harmful content reaching the model |
| Prompt injection | The question, API data and page excerpts are passed as delimited data. Nothing in them can add tools, URLs or sources. Instruction-like page passages are dropped. | "Ignore your rules…", injected text in data or pages |
| Tools | The `govtools` allowlist, schema-checked arguments, timeouts, size caps, no arbitrary URL, recorded-only replay | Server-side request forgery, scraping, runaway calls |
| Cost | The limits in section 9, invite-gated model use, 5 failed sign-ins or invite codes per 15 minutes (429), kill switches (`LIVE_SOURCES=off`, empty key, `MODEL_RUNS_PER_DAY=0`) | Cost amplification ("denial of wallet"), guessing |
| Output | Code-written answers, clarifications and limits (sections 5 and 8), scope and contradiction checks (section 4), a citation for every observation, checked interpretations (section 8) | False or misattributed figures, unsupported claims |
| Monitoring | The trace and evidence are saved with each report; refusals are logged with their check and reason, never the question or password | Unnoticed abuse |

## 11. Tests and evaluation

- **Offline by default.** USAspending responses and EPA pages are replayed from `tests/fixtures/usaspending`, and the model is scripted. Tests marked `live` make real calls and are skipped unless run with `-m live`.
- **What they cover:** the report contract (reopening, citations, bar-to-citation links, ownership, old reports); scope (lowercase states, quarters, timeouts, omitted filters, contradictions with no tool run, duplicate or missing cells); rendering (directions by code, places never "rose"); the MCP server and client (schemas, tampered evidence, fallback, the real subprocess); guardrails; explanations (premise and scope cases, each checker verdict, possible factors, failures); and the guide's JSON examples.
- Behaviour changes are mutation-checked: removing a rule must fail at least one test.
- `scripts/compare_modes.py` runs the ten evaluation questions through the extract path offline, and optionally with the paid model.
- **Not tested offline:** how well the real model writes and checks explanations. Two paid runs of the nationwide why question showed the checker rejecting a stretched sentence and keeping a quoted possible factor.

## 12. Not built, and known limits

- Breakdowns across all states (pagination, completeness), award lists, Treasury outlays and derived calculations (shares, averages, rankings).
- `find_programs`: the two programs are a fixed list (`KNOWN_PROGRAMS`); other names are recognised only to decline them (`data/candidate_topics.json`).
- A separate red-team evaluation set; the guardrail tests cover representative cases.
- Masking individual recipients, which matters only once awards are added.
- The real model has been tried on explanations only for the nationwide why question; the two-state comparison and plain-English requests have not been run with it.

## 13. Decisions the team still owns

1. **Badges with Adam:** how Lovable shows "live", the cross-check status and "verified" side by side (section 3).
2. **Default state basis:** recipient location (section 6), shown on every result.
3. **The course's guardrail list:** match the names in section 10 to the course's terms for the report.
4. **Approved reasons:** whether to approve any agency passage as stating the reason for a specific comparison (an `explains` entry, section 8), after a person checks it.
