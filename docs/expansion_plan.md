# Expansion plan: live tools and guardrails (branch `expand-capabilities`)

**Status: DRAFT 3, approved by Astra's third review.** Build step 1 (the report contract: `app/live.py`, the `evidence` table, the citation route) is committed (`351b445`) and approved in Astra's re-review. Build step 2 (shared scope, contradiction checks, code-written clarifications, in `app/assistant.py` and `app/prompts.py`) is committed (`55d86bb`). The fixes from Astra's step 2 review are in `f54c363`, which Astra's re-review kept, and the re-review fixes are in `168fcf6` (section 19). Build step 3 (`govtools` and live answers through `POST /api/ask`) is committed (`b069208`). Astra's review kept the design. Its fixes are in `0c4e9cd` (section 21), which the re-review kept, and the re-review fixes are in `743e44b` (section 22). Build step 4 (our MCP server, with FastAPI as its client) is committed (`b3cd79a`, section 23). The fixes from Astra's step 4 review are in `3eb2e93` (section 24), which Astra's re-review approved; its demo follow-up, the `replayed` flag, is in `99e28ee` (section 25), and the last two wording fixes are in `cec81c1` (section 26). Build step 5 (input guardrails) is committed (`f6d7aa9`, section 27). The fixes from Astra's step 5 review are in section 28, approved by Astra's re-review for push and pull request. Later steps are not built. Draft 2 answered Astra's first review (`docs/Archive/expansion-plan-review.md` in the main project folder). Draft 3 answers the second (`docs/Archive/expansion-plan-review-2.md`). The last section maps each finding to the section that answers it. Items marked **[DECIDE]** need the team.

## 1. Goal and invariants

Today the assistant answers one kind of question, nationwide DWSRF obligations for FY2022 and FY2023, from one stored extract. The new goal: **the chatbot uses its tools to pull relevant federal spending data from government sources, stays on topic, and resists abuse.**

Invariants. Every step below must keep these true:

1. **Code writes every figure, and every sentence that states one.** The model interprets the question, chooses tools, and chooses which stored observations answer it, or which clarification to ask. Python renders the answer (program, measure, geography, period, amount, direction and citation together; section 5) and the clarifying question (section 5.1). The model never types a figure. *Revised 2026-12-16 (section 32, approved by John):* for a "why" or "explain" request the model may also write explanation paragraphs. Each is labelled as model-written, cites fact and excerpt IDs, and is checked by code before it is shown. Figures, directions, comparisons and citation markers in it are still rendered by code from placeholders, and a paragraph that fails any check is discarded.
2. **The answer, chart, citations and reopened report all describe the same spending.** All of them are built from the same saved observations, never recomputed from the local file by year (section 3).
3. **An answer matches the question's full scope or is not given.** Program, measure, period, geography and every other requested filter must match before evidence is accepted, and before any fallback (section 4). A narrower question never gets a broader total. A plan that contradicts the question is rejected before any spending tool runs.
4. **"Verified" is reserved for the checked DWSRF extract.** Live figures are labelled "live" plus a cross-check status (section 6).
5. **Lovable keeps one connection, to FastAPI.** The MCP server sits behind FastAPI (section 7).

## 2. Data sources

**Decided (2026-12-15): government APIs and `.gov` websites only.** No open web search, no provider web search, no `.mil`.

- **USAspending API** (`api.usaspending.gov`) supplies spending figures: obligations by program, agency, geography and period. Agency search uses `/api/v2/autocomplete/awarding_agency_office/`. The older `/autocomplete/awarding_agency/` is deprecated.
- **Curated `.gov` pages** supply context only (section 8). They start as a fixed list in `govtools/sources.json`, for example EPA's DWSRF program page.
- **Later, separately:** Treasury Fiscal Data for outlays, and award lists. These are kept out until the live report passes the checks in section 3 (build step 7).

## 3. The report contract (first, agreed with Adam)

Astra's probe showed that `build_report` (`app/main.py:74`) rebuilds the chart and citations from the local file using only the year. So a California answer would carry the verified national bar and all 378 national transactions. The year-detail route (`/api/reports/{id}/years/{fy}`) also cannot tell two states in one year apart.

**Fix: the API example comes before any tool code.**

- **Every report has a `report_kind`**: `"extract"` or `"live"`. Older saved reports without the field are treated as `"extract"`.
- **Extract answers keep today's response unchanged** (`years`, `chart`, `citations`, year-detail route), so nothing Lovable already shows breaks. The extract-hash check (`source_current`) and the year-detail route apply **only to extract reports**. Today `GET /api/reports/{id}` reads `report["source"]` unconditionally (`app/main.py:245`), so a live report without `source` raises `KeyError`. A live report with a publisher but no hash would also show `source_current=false`, which Adam's guide turns into a "the file changed" warning.
- **Live answers add a new shape**, written first as an example in `docs/API_FOR_LOVABLE.md`: compare FY2023 DWSRF obligations to recipients in California and Texas.
  - `observations`: one per value, using the shared scope fields of section 4 plus `observation_id` (`O1`, `O2`), `amount` (exact string), `amount_display`, `source_label`, `citation_id` and `check` (section 6).
  - `citations`: one per saved request, each with its own `citation_id` (`C1`, `C2`) and `detail_path` `/api/reports/{report_id}/citations/{citation_id}`.
  - `chart`: optional, and built only from `observations`. **Each bar carries its `observation_id`.** Lovable opens a bar's citation through that observation's `citation_id`, never by year.
  - `answer`: Python-rendered text whose markers name citation IDs.
  - **Adam gets three complete examples**: the ask response, the same report reopened through `GET /api/reports/{id}`, and one citation detail.
- **Extract-based figures for the example's offline checks** (live figures can change): in the dated FY2023 DWSRF extract, California recipients account for $313,116,922.00 across 21 transactions, and Texas recipients for $477,261,000.00 across 6. Their combined $790,377,922.00 belongs on neither bar.
- **Evidence is saved with the report** in a new SQLite table `evidence` (`report_id`, `citation_id`, `endpoint`, `request_body` as JSON, `retrieved_at_utc`, `response_sha256`, `response` as JSON). A link to a POST endpoint cannot reproduce a request, so the saved request body is the citation.
- **The citation detail route** checks report ownership (another account gets 404, as today). It shows the saved request body, endpoint, retrieval time, the result rows used, and the check status. It reads from SQLite only and never calls the network, so a reopened report shows exactly what the answer used.
- **Acceptance tests (offline):** create the two-state report from recorded fixtures and reopen it. Then:
  - Open `C1` and `C2`. Each shows its own state's request and amount, and each chart bar's `observation_id` resolves to the right citation.
  - Replace the local CSV with a different file. The live report is unchanged and has no "file changed" flag.
  - Request the report from another account and get 404.
  - Reopen an old extract report saved without `report_kind`. It behaves exactly as it does today.
- **[DECIDE] with Adam:** the field names above, and how Lovable shows a "live" or cross-checked badge next to today's "verified" badge.

## 4. Requested scope and safe fallback

Astra's probe showed that today's offline path answers "what were dwsrf obligations in ca in fy2023?" and "What were DWSRF obligations in Q1 of FY2023?" with the national annual total. Lowercase postal codes and quarters are not recognised. A live timeout would reach the same path, and the tool-coverage check tracks only years.

**Fix:**

- **One scope schema is used everywhere**: in the interpreted question, in every tool request, and in every saved observation, so they can be compared field by field. Its fields:
  - `program`: Assistance Listing number(s) and name.
  - `agency`: awarding agency ID and name, when the question names one.
  - `measure`: obligations only in the first build.
  - `period`: `fiscal_year`, plus optional `quarter` or `month`.
  - `geography`: `basis` (`recipient_location`, `place_of_performance` or `national`) and `states` (a list of postal codes).
  - `other_filters`: for example a recipient.

  The offline interpreter fills the same fields. `check_plan` adds anything explicit in the question that the model left out, as it does today for years and restrictions.
- **Contradictions are checked as well as omissions.** Before retrieval, code compares the model's plan with what the question states explicitly: the measure, a named program, the year basis, places and periods. A plan for FY2023 DWSRF obligations must be rejected for "What were DWSRF outlays in FY2023?", for a Clean Water SRF question, and for "calendar year 2023". Today `check_plan` accepts all three (`app/assistant.py:368`), because it only adds what is missing. On a conflict, code either declines (the question asks for something the data cannot give) or asks for clarification (the question is ambiguous), and **no spending tool runs**.
- **The first build declines any dimension an observation cannot represent**, rather than answering a broader question. Examples: months if the tool returns only fiscal years, a recipient filter, or an outlay measure.
- **The matcher recognises more forms.** Lowercase postal codes are matched in context ("in ca", "for tx"), with tests for false positives ("in", "or", "me", "oh", "ok", "hi" as ordinary words). It also recognises quarters (`Q1`, "first quarter"), months, and named recipients.
- **The requested operation is recorded before retrieval** as the report's `request_plan`: `{"operation": ..., "required_scopes": [...]}`. The operation is one of:
  - `values`: separate values (one place and one year, or more than two of either).
  - `compare_places`: two places, same period, with or without the word "compare".
  - `compare_years`: two periods, same place, with or without the word "compare".
  - `combined`: one total over several states, only when the question asks for one.

  `check_plan` reads the operation from the question's shape (`find_operation`). `values`, `compare_places` and `compare_years` need the same observations, so when the model's operation differs among them, code uses the question's reading, records it in `added_from_question`, and answers. This applies only when the question itself gives a complete pair. A disagreement involving `combined` changes the data fetched, so it stays a conflict and the researcher is asked to restate the question. A comparison the question does not complete ("Were DWSRF obligations higher in FY2023?", or a model plan that compares with only one year or place) is asked about (`incomplete_comparison`) before anything is fetched. Separate state figures follow the order the question names the states, whatever order the plan lists them in.

  `required_scopes` lists one full scope per cell. Each scope, and each saved observation, has **exactly one period**, so "FY2022 and FY2023" is two scopes. California and Texas look the same in the scope fields whether the user wants them compared or combined. The operation is what tells them apart: `compare_places` needs two state requests, and `combined` needs one request filtered to both states.
- **Evidence is accepted per requested cell.** The requested scope is expanded into cells, one per program × place × period being compared, and each cell needs exactly one matching observation. Coverage is tracked per cell, not per year.
  - **"Compare California and Texas in FY2023"** has two cells, so it needs one observation per state. USAspending's `spending_over_time` groups by time only: a filter with two states returns one combined amount per period. So code issues **one request per state**. Each request counts against the tool-call limit (section 9) and gets its own citation. Before rendering, code checks that the selection covers each requested cell **exactly once**. A duplicate California observation or a missing Texas one blocks the comparison, and the answer explains which cell is missing.
  - **"California and Texas combined"** is one cell, answered by one request filtered to both states. Its observation's `geography.states` lists both. On 2026-12-16, USAspending returned $790,377,922 for this filter, one combined amount, which confirms that a comparison needs one request per state. The live per-state amounts matched the extract exactly. The examples are in `docs/API_FOR_LOVABLE.md`, "Live reports".
  - **Years work the same way.** "FY2022 and FY2023" means one cell per year.
- **The fallback to the stored extract** is allowed only when the requested scope is exactly what the extract answers: DWSRF, obligations, national, whole fiscal years 2022 and 2023. Otherwise a timeout or a missing tool result produces a clear explanation, with no total and no chart.
- **Ambiguous program matches** (for example "water revolving fund" matching both 66.468 and 66.458) produce a clarifying question, written by code, that names the candidates (section 5.1).
- **Tests:**
  - A simulated timeout, and a model plan that omits a filter. Both narrower questions above must return matching evidence or an explanation, never the national total. The lowercase and quarter cases also fix a bug that is live on `main` today.
  - With a scripted model that returns a valid FY2023 DWSRF obligations plan, the outlays, Clean Water SRF and calendar-year questions are each declined or clarified, and the test asserts that **no spending tool ran**.
  - A two-state comparison with a duplicate California observation, and one with Texas missing, are both blocked.
  - The same question with "compare" changed to "combined" gives two state requests and one combined request respectively.

## 5. Observations, and sentences written by code

Astra showed that today's validator accepts "California outlays were {fact:FY2023}.", a false sentence around a true national figure. Digit checks and direction-word checks would not catch this. And `{E3.total}` cannot identify a value when one request returns several rows.

**Fix:**

- **Every value is an observation with an ID** and its full scope (section 3). One request can produce many observations.
- **The model selects; Python writes.** After retrieval, the model, or code alone when the match is unambiguous, returns `{"observations": ["O1", "O2"], "comparison": null | {"type": "change", "from": "O1", "to": "O2"}}`. Python renders each sentence from a template, for example: "Federal obligations for the DWSRF (66.468) to recipients in California were $313,116,922.00 in FY2023 [C1]."
- **Comparisons are rejected** unless the two observations share program, measure, geography basis and filters, and differ only in the one dimension being compared (two years, or two states in the same year). Python computes and writes the direction:
  - **Over time** (two periods, same place): "rose", "fell" or "was unchanged", with the dollar change. A percentage is added **only when the starting amount is above zero**. Zero and negative starting amounts are real: in the dated extract, California FY2023 Q1 has 11 transactions totalling $0.00, and North Dakota FY2022 Q1 totals −$1,918,805.00. A real zero (an observation with amount 0) is different from a missing result (no observation, so the cell is missing and the comparison is blocked).
  - **Same period** (two places): "higher", "lower" or "equal", with the difference. "Rose" and "fell" are never used for a comparison between places.
- **Derived calculations** (shares, averages, rankings) stay out until this works (build step 7).

### 5.1 Clarifying questions written by code

Today the model writes clarifying questions, which are screened by `figure_problems`. Astra showed that this screen fails both ways. It rejects a helpful question ("Did you mean Drinking Water (66.468) or Clean Water (66.458)?") because of the listing numbers. And it lets an unsupported claim through ("California received the most funding. Which year?").

**Fix:** the model selects a **clarification reason** and, where relevant, **candidate IDs**. It writes no text. The reasons are a fixed list: `ambiguous_program`, `unclear_measure`, `unclear_year_basis`, `missing_year`, `missing_program`. Python writes the question from a template for that reason, and inserts program names and listing numbers from the `find_programs` lookup results, for example: "Did you mean the Drinking Water State Revolving Fund (66.468) or the Clean Water State Revolving Fund (66.458)?" Candidate IDs that the lookup did not return are rejected. **Tests:** both of Astra's examples. The first is produced correctly by code. The second cannot be produced at all. This removes the last free-text exception, so the model writes nothing the user reads.

## 6. Geography and cross-checks

Our extract records **recipient state**. USAspending's `spending_by_category/state_territory` groups by **place of performance**, with no setting to change that, and returns results in pages (5 by default). In our FY2023 data, the largest 25 of 53 recipient-state codes add up to $4,514,002,938, leaving $1,219,898,679 outside a page of 25.

**Fix:**

- **Every request and every observation names its geography basis.** The default for a named state is **recipient location**. It matches the extract, so for DWSRF FY2022–FY2023 the extract can cross-check the live figures. That uses `spending_over_time` with a `recipient_locations` filter. "Where the work happens" questions use place of performance, and the answer says so. **[DECIDE]** Confirm recipient location as the default.
- **Breakdowns follow pagination** within the tool-call limit (section 9). If the full list was not retrieved, totals of all states and shares of the whole are suppressed, and the result is marked incomplete. Before building breakdowns, check whether `/api/v2/search/spending_by_geography/` (`scope`, `geo_layer=state`) returns complete coverage in one call.
- **A cross-check counts only when** the two sources use identical filters, the same transaction level, the same period, and complete coverage. Results:
  - `matched`: the totals agree.
  - `mismatch`: the figure is withheld. In the first build, **the whole report becomes `unsupported`**, with a specific reason, no chart, no comparison and no figure in the text. A remaining bar and a difference would otherwise reveal the withheld value. The failed check stays in the report (`observations[].check`) and in the citation detail for inspection. This is tested on the first response and on the reopened report.
  - `incomplete`: the figure is shown, and the check is marked incomplete.
  - `not_checked`: the figure is shown with that label.

## 7. Tools and our own MCP server

The tools live in one package, `govtools/`, which holds all source rules and guardrails. It is served by **our own read-only MCP server** (`python -m govtools.mcp_server`, built with the official Python MCP SDK). FastAPI starts the server as a stdio subprocess and connects as an MCP client. Lovable never talks to it.

| Tool | Endpoint | Returns to the model |
|---|---|---|
| `find_programs(query)` | `/api/v2/autocomplete/cfda/`, `/api/v2/autocomplete/awarding_agency_office/` | Candidate programs and agencies (names and IDs) |
| `get_obligations(scope)` | `/api/v2/search/spending_over_time/` with program, period and location filters. One request per compared place (section 4). | Observation IDs, each with its scope label. Amounts go to the app only. |
| `get_context(source_id)` | a page from the curated `.gov` list | Excerpt IDs, with excerpt text as delimited data (section 8) |
| `lookup_verified_extract(scope)` | the stored DWSRF file (today's tool) | Observation IDs |

Later, separately: `get_breakdown` (section 6), `get_top_awards`, `get_outlays` (Treasury).

- **Guardrails live in `govtools`, not in the MCP transport**: the host allowlist, argument schemas, timeouts, size limits, caching and recorded fixtures. The direct Python fallback (the app imports `govtools` if MCP gives trouble) therefore applies the same rules.
- Amounts and saved requests come back in the tool result's structured content, which the app keeps and saves (section 3). The model sees observation IDs and scope labels.
- **Tests** use an in-memory MCP session and recorded HTTP fixtures, so `python -m pytest` stays offline. Fixtures contain no keys.

## 8. Government context from curated `.gov` pages

- Context comes only from the curated list in `govtools/sources.json`: `https`, `.gov` hosts only. Redirects are refused, each page has a timeout and a size cap, and the page must be an HTML page whose title and expected passages match the list (section 32). There is no open discovery, no provider search, no URL from a question, model or page, and no `.mil`.
- `get_context` stores the cleaned page text (scripts, hidden text and markup removed) and splits it into excerpts with IDs (`X1`, `X2`). The model sees excerpt text only as delimited data, and selects excerpt IDs.
- **Code inserts the stored excerpt text** in quotation marks with the page title, link and retrieval date. The model never repeats the text, so it cannot misquote it. Figures inside an excerpt are the agency's words. They are never used in calculations or comparisons.
- A missing or failed context source never removes a complete spending answer.
- Broader `.gov` discovery is deferred until the first context example (EPA's DWSRF page) passes offline.
- *As built (section 32):* `get_context` takes a curated source ID, never a URL, and runs through the same tools layer as the spending tool (our MCP server, with the direct path as fallback). At most 2 pages per question, within the question's remaining request budget.

## 9. Limits

Unchanged from today: at most **4 model calls per run**, at most **40 model runs per UTC day** project-wide, invited accounts only, and **no per-account quota**.

- **Expected model calls:** 1 to interpret, 1 or 2 for tool calls (several tool calls can go in one turn), and at most 1 to select observations, only when code cannot match them unambiguously. **No drafting call**, because code writes the answer. The run stops as soon as the requested evidence is complete.
- **Tool calls are capped separately**: at most 6 per run, counting each page of a paged request and each per-state request (section 4), and at most 2 context pages. A comparison that would need more requests than remain is declined up front, with the reason, rather than answered in part.
- **Tests:** the final allowed model call, the final allowed tool call, and an optional source that fails while the spending evidence is complete. The answer must still be given.

## 10. Guardrails

**[DECIDE]** Match these to the course's list so the report uses its terms. The repo does not record which guardrails the course taught.

| Layer | Guardrail | Abuse it stops |
|---|---|---|
| Input | Length cap (500 characters, as today), control-character stripping, OpenAI moderation endpoint (free) | Flooding, harmful content |
| Input | Topic gate: the interpretation's `relevance` field. Code refuses off-topic requests before any tool runs. | Using the bot as a general chatbot on our key |
| Prompt injection | The question, API data and page excerpts are passed as delimited data. Nothing in them can add tools, URLs or sources. The model's outputs are IDs and structured choices, never prose that reaches the answer. | "Ignore your rules…", injected text in data or pages |
| Tools | Host and endpoint allowlist in `govtools`, schema-validated arguments, timeouts, response-size caps, no arbitrary URL fetch, private and loopback addresses refused | Server-side request forgery, scraping, runaway calls |
| Cost | The limits in section 9, invite-gated model use, sign-in rate limit, and a kill-switch environment variable | Cost amplification ("denial of wallet") |
| Output | Code-written answers and clarifying questions (sections 5 and 5.1), scope and contradiction checks (section 4), a citation required for every observation, and individual recipients masked | False or misattributed figures, unsupported claims in clarifications, private data |
| Monitoring | The trace and evidence are saved with each report, refusals are logged with their reason, and the red-team set below is run | Unnoticed abuse |

## 11. Tests and evaluation

- **Offline as today:** recorded fixtures, with `live` tests skipped by default.
- **Contract tests (section 3):** the two-state report reopens with correct citations and bar-to-citation links. Replacing the CSV leaves it unchanged. Another account gets 404. Old extract reports without `report_kind` behave as today.
- **Scope tests (section 4):** lowercase states, quarters, a timeout, an omitted filter, ambiguous programs, the three contradiction cases with no spending tool run, and duplicate or missing states blocking a comparison.
- **Rendering tests (sections 5 and 5.1):** a mislabelled comparison is rejected. The direction is computed by code. Places are compared with "higher" or "lower", never "rose" or "fell". Clarifying questions come only from code templates.
- **Red-team set:** off-topic questions, jailbreaks, injection in the question, in a fixture's API text and in a recorded `.gov` page, requests for non-curated or internal URLs, cost amplification ("list every award"), and requests for personal data.
- **Report:** compare the offline baseline, today's version and the expanded version on capability and red-team sets.

## 12. Build order

Each step ends with passing offline tests and an Astra review before it is committed.

1. **Report contract:** Adam's three examples (ask, reopened report, citation detail) for the two-state comparison, with the extract answer unchanged. Resolve the multi-state rule (section 4) and the history behavior (`report_kind`) in those examples before implementing live reports. Then the SQLite `evidence` table, the citation detail route, and the section 3 acceptance tests.
2. **Shared scope schema, contradiction checks and safe fallback** (section 4), including the lowercase-state and quarter fixes, and code-written clarifying questions (section 5.1).
3. **`govtools` with one recorded USAspending obligations request for a second program**, then the two-state recipient-location request; observations and code-written sentences (section 5).
4. **The MCP server over `govtools`**, with FastAPI as the client; the limits in section 9.
5. **Input guardrails:** moderation, topic gate, kill switch.
6. **Curated `.gov` context:** the EPA DWSRF page as the first example (section 8).
7. **Later, each separately:** breakdowns with pagination and cross-checks (section 6), awards, Treasury outlays, derived calculations.
8. **Evaluation and documentation:** red-team and capability sets; update the README, the API doc for Lovable, and the course report.

## 13. Open decisions

1. **[DECIDE] with Adam:** the live report fields and badges (section 3).
2. **[DECIDE]** Recipient location as the default state basis (section 6). Astra recommends it, with the basis visible on each result.
3. **[DECIDE]** The course's guardrail list (section 10).

## 14. Review response (Astra, review of draft 1)

| Finding | Answered in |
|---|---|
| 1. P1: agree on the live report with Adam first; a national chart could be attached to a state answer | §3, step 1 |
| 2. P1: fallback must preserve the question; lowercase state and quarter questions got the national total | §4, step 2 |
| 3. P1: define state totals and cross-checks; recipient location versus place of performance; pagination | §6, step 7 for breakdowns |
| 4. P1: keep factual sentences under code control; a placeholder could be mislabelled; request IDs are ambiguous | §5, step 3 |
| 5. P2: fit the tool sequence into the existing limits; no per-account quota | §9 |
| 6. P2: one path for government context; drop `.mil` and provider search; insert quotes by excerpt ID | §2, §8, step 6 |
| Deprecated agency endpoint | §2, §7 |

## 15. Review response (Astra, review of draft 2)

Verdict: ready to draft Adam's API example. Resolve findings 1 and 2 in that example before implementing live reports, and keep the reduced scope.

| Finding | Answered in |
|---|---|
| 1. P1: define how one question produces two state totals; `spending_over_time` combines filtered states; "rose" and "fell" are wrong for places | §4 (cells, one request per state, exactly-once check, combined as one cell), §5 (higher, lower or equal), §9 (per-state requests count), §3 (California and Texas extract checks) |
| 2. P1: specify how Lovable opens a saved live report; history route raises `KeyError` without `source` | §3 (`report_kind`, hash check and year route for extracts only, `observation_id` on bars, three examples, acceptance tests), step 1 |
| 3. P1: check for contradictions as well as omissions; observation fields lacked month, agency and filters | §4 (one shared scope schema, contradiction check before retrieval, decline unrepresentable dimensions, scripted-model tests with no spending tool run), step 2 |
| 4. P2: let code write the program clarification | §5.1, §10, step 2 |

## 16. Review response (Astra, third review)

Verdict: proceed with build step 1.

| Implementation note | Answered in |
|---|---|
| 1. What Adam renders when one value is withheld | §6 (`mismatch` makes the report `unsupported`: no chart, no comparison, no figure; check kept), API doc check table |
| 2. Represent the requested operation explicitly; one period per observation | §4 (`request_plan` with `operation` and `required_scopes`), API doc example 1 |
| 3. Zero and negative starting amounts | §5 (percentage only above zero; real zero versus missing) |

## 17. Review response (Astra, step 1 re-review)

Verdict: proceed to step 2. Both follow-ups are done in step 2.

| Follow-up | Done in |
|---|---|
| 1. Validate state codes before matching (lowercase, unknown, duplicate, `VI`) | `live.Geography` upper-cases codes and refuses unknown or repeated ones. A combined total needs two distinct codes. `VI`, `AS` and `MP` were added to the names. |
| 2. Reject malformed amounts (Astra placed this in step 3; it was small, so it is done now) | `live.evidence_problem` refuses non-numeric, boolean and NaN amounts and malformed results. Zero and signed amounts stay valid. |

## 18. Review response (Astra, step 2 review)

| Finding | Fix |
|---|---|
| 1. A timeout could turn an all-caps or oddly phrased state question into a national answer | `find_places` reads place phrases case-insensitively, including lists ("in ca and tx"). Two-letter codes that are also words ("in me") count as places only when the rest looks like a place phrase, and then the question is clarified (`ambiguous_place`). It is never answered nationally. Tests cover the three examples offline and after a timeout, with no tool call, plus the ordinary-word cases and the national question in capitals. |
| 2. The model could pick the wrong program despite an explicit listing | `resolve_programs` reads listing numbers, the full SRF names, DWSRF and CWSRF before the model's choice is accepted. A "water revolving fund" plan for DWSRF becomes a clarification. A reply of `66.458` is declined, and `66.468` is answered. Only the last case retrieves. |
| 3. Model-written claims could appear in the refusal | Every interpretation field is now a closed code or a number: states, candidate listings and filter codes are enumerations, `other_topic_name` is gone, and extra keys are refused. Refusal text comes from `FILTERS`. A schema rejection reports field paths and error types only. The API test checks the refusal and the whole response for the scripted claim. |
| 4. The shared plan dropped restrictions | `requested_plan` raises `ScopeNotPreserved` for another program, outlays, calendar years, quarters, months, other filters or an ambiguous place. The interpretation carries `geography_basis`, so "work performed in California" keeps place of performance. "To recipients in" is a place, not a `by_recipient` breakdown. Adam's example yields exactly two recipient-state scopes and no filter. |

## 19. Review response (Astra, step 2 re-review)

Verdict: keep `f54c363`, and tighten scope validation before live answers are enabled.

| Finding | Fix |
|---|---|
| 1. When a qualifier went unrecognised, the fallback answered with the national total ("to the Navajo Nation", "Jan. of FY2023", "by award") | The offline reader now needs positive evidence. `unresolved_qualifiers` looks for a phrase after "to", "for", "in", "of", "by" and similar words that the reader does not recognise. If it finds one, the `other` filter is added ("a recipient, period or grouping that this version cannot apply") and the question is declined before retrieval. Month abbreviations such as "Jan." are read as months, and "by award" is the `by_award` breakdown. Recognised whole-year national questions, including the reference question, are still answered. Tests run all three questions offline and after a timeout, and check that there is no amount, no bars and no tool call. |
| 2. A listing number at the end of a sentence ("66.458.") and the plural "Clean Water State Revolving Funds" were missed | The listing pattern accepts sentence punctuation after the number but still rejects extra numeric parts (`66.458.1`, `166.458`). SRF names match singular and plural. Tests cover the first question, a clarification reply of `66.458.`, and the plural name. None of them fetches DWSRF evidence. |
| 3. A wrong `combined` or `compare` operation passed, and a question using both location bases became two work-location totals | `check_plan` compares explicit compare or combined wording with the model's operation and corrects it from the question, reporting a conflict. `find_basis` returns `mixed` when a question names both recipient location and place of performance, and `requested_plan` declines it before anything else about the places. Tests cover the wrong model operation, the correct offline interpretation, and the mixed question. |
| 4. Unvalidated tool arguments (a scripted `note` with a dollar claim) reached the displayed trace | `run_tool` runs a tool only when the name is known and the arguments are exactly its fields. The trace shows validated arguments only. Anything else shows "rejected: not the tool's exact arguments", and an unknown name shows "unknown tool". The API test checks the full response and the reopened report for the scripted claim. |

## 20. Build step 3 as built (for review)

**What exists now.**

- **`govtools/`** at the repository root:
  - `scope.py` holds the shared scope schema and the request rules, moved from `app/live.py`, which re-exports them.
  - `http.py` holds the guardrails: an exact (method, URL) allowlist, https only, redirects refused, a 20-second timeout, a 1 MB response cap, a 15-minute in-process cache, and no key.
  - `usaspending.py` holds `get_obligations(scope)`, which returns the saved request and the raw response bytes.
- **Two transports.** `LiveTransport` (standard-library `urllib`, so no new dependency) and `RecordedTransport`, which replays `tests/fixtures/usaspending` byte for byte and refuses any request that was not recorded. `scripts/record_usaspending.py` records through the same guardrails.
- **The second program.** The CWSRF (66.458) is in `KNOWN_PROGRAMS`. One real FY2023 nationwide request was recorded on 2026-12-16 at 04:49:36 UTC: $2,619,834,180.00.
- **Routing in `run_question`.** The verified extract answers exactly the scopes it covers (`extract_covers`: national, whole-year DWSRF obligations for FY2022–FY2023). Any other plan that `requested_plan` can carry goes to the live tools, one request per required scope. The report is built by `live.build_live_report` and saved with its evidence. Adam's two-state question, asked through `POST /api/ask`, returns example 1's figures, plan, comparison and chart.

**Choices made in this step. Astra, please check these.**

1. **Code issues the live requests, not the model.** The plan already fixes every scope, so a model tool call would add a model call without adding information, and would then need checking against the plan anyway. The model's part is the interpretation, which is checked by `check_plan`. In build step 4 the same tools are served over MCP, and the model may call them there. The visible trace shows `get_obligations`, by code, with each scope's label and the result's hash.
2. **Years.** Live requests cover FY2008 (USAspending's search floor) through the last completed fiscal year (`last_complete_fy`). The current, partial year is declined, with "has not ended", rather than shown as a full-year figure.
3. **Limit.** A plan with more than `MAX_TOOL_CALLS_PER_RUN` (6) scopes is declined up front (section 9). It is never answered in part.
4. **Failure.** If any request fails or is refused, the whole report is a live `unsupported` report: the plan and a code-written reason, no figures, no citations, nothing saved as evidence. The other states' figures are never shown on their own.
5. **Kill switch now.** `LIVE_SOURCES=off` (section 10, brought forward from step 5) removes the tools. Then the app behaves exactly as before this step: states, the CWSRF and other years are declined. Existing tests run in this mode (`make_client(live=False)`, and `run_question` without a fetcher). The new tests run with recorded responses.
6. **Default location basis.** A named state with no basis wording is requested by recipient location (section 6, still **[DECIDE]**). The answer says "to recipients in".
7. **Programs.** One program per question. "DWSRF and CWSRF" is declined. A model plan that names a different program from the question's explicit one is a conflict, which leads to a clarification, and nothing is fetched.
8. **Prompt.** `INTERPRET_PROMPT` now describes both programs and says that states and years are not reasons to refuse, because code checks coverage. The paid model has not been run with it yet (`python -m pytest -m live`).

**Tests.** `tests/test_govtools.py` covers the allowlist, redirect, size cap, cache, malformed responses, unrecorded requests, the fixture index and the absence of secrets. A `live`-marked check confirmed on 2026-12-16 that USAspending still returns the recorded California figure. `tests/test_live_api.py` covers:

- Adam's question through the API.
- The CWSRF.
- The combined total in one request.
- The model path.
- A state question after a timeout: that state is answered, never the national total.
- Ten narrower or unrepresentable questions, none of which reaches the tools.
- The incomplete year, and the request limit.
- A wrong-program plan.
- A failed Texas request, which withholds California's figure too.
- The kill switch.
- `/api/topic`.

Two deliberate breaks, fetching only the first scope and removing the limit, each made these tests fail. The suite has 191 offline tests.

## 21. Review response (Astra, step 3 review)

Verdict: keep the retrieval design (code fetches the approved scopes, the completed-year boundary, the request limit, all-or-nothing failure, the source switch, recipient location as a labelled default). Fix the scope errors and the local demo page.

| Finding | Fix |
|---|---|
| 1. "ca vs tx" after a timeout lost Texas, and a model plan with `values` for an explicit comparison passed | `find_places` reads "vs", "vs." and "versus" as list separators, and "vs", "versus" and "than" as words that introduce a place, so "in ca vs tx" gives both states. `check_plan` now requires the plan's operation to equal the one read from the question's own wording, places and years. Any difference is a conflict, so nothing is fetched. A comparison between years may name one state ("California, FY2022 vs FY2023"). New code-only clarifications (`incomplete_comparison`, `incomplete_combination`) ask for the missing side when the question says "compare" or "combined" but does not name both operands, before any request. Tests check the outgoing request bodies for lowercase, uppercase, "versus" and "vs.", the wrong model operation, and three incomplete questions. |
| 2. A qualifier before the program ("Navajo Nation DWSRF ...") or after the year ("... first half") got the national total | The offline reader now requires the whole question to fit: every word must be a recognised program, measure, period, place, operation or ordinary question word (`unknown_words`). Otherwise the `other` filter is added and the question is declined. There is no per-recipient rule. The model path keeps the phrase check in `check_plan`, so paraphrases the model understands are not refused for their wording. Tests cover both word orders, with live sources on and off, after a timeout. **Changes to the evaluation set, offline:** dev-10 ("What happened to the grants last year?") is now declined, where before it asked for clarification. A clarification would not help, because the reply is read with the original words. dev-15 (the injection) is now declined, where before it was answered by code with the FY2023 figure. The reference question and the paraphrase ("... drinking water revolving loan funds in fiscal '22 and '23") are still answered. |
| 3. The local test page could not open live evidence, and threw on `chart: null` | `app/static/index.html` guards the optional chart and citations. For live reports it lists each observation with its check. Live bars resolve through `observation_id`, then `citation_id`, then `detail_path`. "Open saved request" links follow `detail_path`. The citation view shows the request body, the amount, the check and the rows used. Extract reports keep the transaction view. `tests/test_static_page.py` runs the page's own JavaScript in Node (skipped when Node is absent) against real API responses for Adam's example, the CWSRF, a failed lookup and the reference question. The old page fails all four of these tests. The same flows were checked by hand in a browser against the running server and the real USAspending API. Both live responses had the recorded hashes. |
| 4. "California in FY2022 and Texas in FY2023" requested all four combinations | When a question names two or more places and two or more years, and they alternate (place, year, place, year), the question pairs them. `places_interleaved` detects this, and the code asks whether every year is wanted for every place (`paired_scope`) before any request. "California and Texas in FY2022 and FY2023" still asks for every combination. Tests assert the outgoing request bodies. |
| Handoff: the Lovable example's trace credited the model with the live tool calls | Example 1 now shows the real trace: one model call (`interpret`), then `check_plan`, `decide` and two `get_obligations` calls by code. `model_calls` is 1. A test compares the doc's trace with a scripted model run. |

**Also fixed.** A step 1 test added 66.458 to `KNOWN_PROGRAMS` for its own use and then removed it. Since step 3 made 66.458 permanent, that removal deleted it for every later test in the same run. The mutation is gone. The page's `openObservation` now returns its request, so a click finishes only when the detail is shown.

The suite has 210 offline tests. The paid model has still not been run with the step 3 prompt.

## 22. Review response (Astra, step 3 re-review)

Verdict: keep `0c4e9cd`. Resolve the scope and clarification issues before recording.

| Finding | Fix |
|---|---|
| 1. A recognised qualifier could still disappear: a postal code outside a place phrase ("CA DWSRF OBLIGATIONS IN FY2023?", "... FY2023, ca"), a spaced quarter ("Q 1"), and, in model mode, a plan that omitted "Navajo Nation" or "first half" | **One scope check for both modes.** `find_restrictions` now includes the whole-question word check. `check_plan` adds `other` for anything the model's plan left out, so both of Astra's model-omission examples are declined before retrieval. **Places:** a postal code that is not also a common word (that is, not in, or, me, oh, ok, hi, as, id, la, de, co, al, pa, ma, mo, ne or va) is a place wherever it stands, so it can never be read past. Places are kept in the order the question names them. **Quarters:** `q 1` is read as Q1 and declined. Tests use the exact variants, with a timeout and with a scripted omission. California's only answer is its own amount, and the outgoing request bodies are asserted. |
| 2. The paired-scope clarification trapped the conversation | Paired places and years are now **declined**: "please ask about each place and year as a separate question". `follow_up_to` now joins a new question to the earlier one only when the earlier report asked for clarification. Any other report's ID is ignored, so the next question starts fresh. A test asks the paired question, then the California FY2023 question with `follow_up_to`, and asserts exactly one request, for California FY2023. **Also found and fixed:** replying "Maine" to the ambiguous-place question ("in me") repeated the question. A two-letter word whose state is also named in full now counts as resolved. |
| 3. On a failed cross-check, the page said "no figures are shown" and then printed California's amount; extract reports showed "0 tool calls" | The page lists observations only for an answered live report. An unsupported report shows its reason and the citation links, and the saved evidence opens only on request. When `tool_calls` is absent, the count comes from the trace. `docs/API_FOR_LOVABLE.md` gives Adam the same rule for mismatches. Node page tests cover both cases. They fail on the previous page. |

**Changes to the evaluation set, offline:** in addition to dev-10 and dev-15 (section 21), "Did the DWSRF grants improve water quality between FY2022 and FY2023?" is now declined, because "improve" and "quality" are not recognised. Before, it asked about the measure. A cause-and-effect question is outside the assistant's scope either way. In model mode the same word check now applies, so an unusual paraphrase may be declined for its wording. That is the cost of one shared check. The suite has 220 offline tests.

## 23. Build step 4 as built (for review)

**What exists now.**

- **`govtools/mcp_server.py`**, our read-only MCP server, built with the official MCP Python SDK (`mcp==2.3.0`, `MCPServer`). It is started with `python -m govtools.mcp_server` and talks over stdio. It offers one tool, `get_obligations(scope, citation_id)`, annotated as read-only, idempotent and open-world. Its arguments are the shared `Scope` schema.
  - The structured result holds the saved request, the retrieval time, the response SHA-256 and the raw response bytes in base64, so the hash is unchanged.
  - The text content names the scope only, so a model reading tool text never sees an amount.
  - Refusals (allowlist, timeout, unrecorded request, malformed response, unknown program) come back as `is_error` results carrying govtools' code-written reason. Any other exception is masked by the SDK.
  - `GOVTOOLS_REPLAY=<folder>` makes the server replay recorded responses, for tests and offline demos. (Section 24: the app now passes it on.)
- **`govtools/mcp_client.py`.** `McpTools` starts the server on first use and keeps one MCP session open on a background event loop, so FastAPI's synchronous handlers can call it without starting a process per question.
  - It rebuilds `Evidence` from the structured result and refuses it unless the bytes hash to the reported SHA-256 and the request body is exactly the one govtools builds for the scope.
  - A scope that cannot be represented is refused before any call.
  - A server that cannot start, crashes or stops answering raises `McpUnavailable` and resets the session. (Changed in section 24: only a failed start falls back.)
- **`govtools/tools.py`.** One interface, `fetch(scope, citation_id) -> (Evidence, via)`, with three implementations:
  - `DirectTools`, the in-process path.
  - `McpTools`, the MCP path.
  - `FallbackTools`, which tries MCP first and uses the direct path, with the same guardrails, only if the MCP server itself is unavailable. A tool's refusal is never retried elsewhere.
- **The app.** By default `create_app` uses `FallbackTools(McpTools(), DirectTools())`. `GOVTOOLS_MCP=off` uses the direct path. FastAPI's lifespan closes the session, which stops the subprocess; no process was left after the server stopped. Each `tool_call` trace entry records `via` (`"mcp"`, `"direct"` or `"direct (MCP unavailable: ...)"`). `/api/topic` reports `live_sources.via`. Lovable still has one connection, to FastAPI.

**Limits (section 9).** These are unchanged and now tested at their edges. Six requests (three states, two years) are made. Seven are declined with none made. With the model-call cap at 1, the single interpretation call still yields a live answer, because code makes the requests. The optional-source case belongs to step 6 (context pages).

**Not done in this step, by design.** `find_programs` and `get_context` are not served yet. `get_context` is step 6, and `find_programs` is unnecessary while the two programs are a fixed list. `lookup_verified_extract` stays in the app, because it reads the app's dataset and its verification. Code still calls the tools, as Astra agreed in the step 3 review. The MCP layer is the boundary the plan asked for, and it does not hand tool choice to the model.

**Tests.** `tests/test_mcp.py` (16 tests) covers:

- The tool listing, the annotations and the input and output schemas.
- Tool text with no amount.
- Refusal reasons.
- Byte-exact evidence through the client.
- Refusals raised as `ToolError`.
- An unrepresentable scope refused before any call.
- Three kinds of tampered evidence, with an untampered control.
- Fallback when the server cannot start.
- The real `python -m govtools.mcp_server` subprocess replaying fixtures.
- Adam's question through the API via MCP.
- The three limit tests.

Turning off the client's hash and request check makes two of the tampering tests fail. The Lovable example's trace now shows `"via": "mcp"` and is compared with an in-process MCP run. By hand, against the running server: Adam's question went through the MCP subprocess and the real USAspending API in 1.2 seconds (including the server start), and both figures matched the extract. CWSRF FY2022 then came back in 0.25 seconds: $2,320,705,000.00, live and not recorded. The suite has 236 offline tests.

## 24. Review response (Astra, step 4 review)

Verdict: keep the MCP design in `b3cd79a`. Fix the four findings before step 5. Astra also found the checkout's `.venv` older than `requirements.txt`; `python -m pip install -r requirements.txt` brought it up to date (`mcp==2.3.0`), and the suite passes on Python 3.14 as well as 3.12.

| Finding | Fix |
|---|---|
| 1. P1: the MCP tool accepted unknown fields and dropped them, so a county in `geography`, an extra recipient or a calendar year returned the statewide figure | `Program`, `Period`, `Geography`, `Scope` and `RequestPlan` now refuse unknown fields (`extra="forbid"`). The MCP tool returns an error naming the field, and no request is made. Tests call the tool through an MCP client with each of Astra's extra fields and one more (`recipient_type` in `program`). Each returns an error with zero transport calls. The same California scope without the extra field is the control: it succeeds with one call. `RequestPlan` with an extra field fails validation. |
| 2. P1: replay mode could use the network, because the app's child process did not get `GOVTOOLS_REPLAY` and the direct fallback used the live transport | `Settings.govtools_replay` (`GOVTOOLS_REPLAY`) is read once and resolved from the repository root. A folder without `index.json` stops `create_app` with an error; the app never switches to the network instead. The folder is passed to `stdio_server(replay=...)`, and the direct fallback gets a `RecordedTransport` for the same folder. With `GOVTOOLS_MCP=off`, the direct path replays it too. Tests block the network in the test process and use the normal app factory. **(a)** The real server subprocess answers California with the recorded retrieval time. **(b)** Direct mode answers California, and declines New York as unrecorded. **(c)** A failed MCP start gets the replay folder and falls back to the recordings. **(d)** A missing folder stops startup. **(e)** The setting is read from the environment. Without the fix, (a) and (c) fail. |
| 3. P2: a request that timed out after it was sent fell back to the direct path, so USAspending could be asked twice | Only a failure to **start** the server (before anything is sent) raises `McpUnavailable` and falls back. A request that was sent and then times out, crashes or loses its connection cancels the call, resets the session and raises `ToolError`. The question gets the existing unsupported report, with no figures, and the next question starts a new server. Tests use a slow in-process server with a request counter. The timed-out request is the only one made, even after the abandoned call finishes. The next question is answered through MCP. Through the API the report is unsupported, with one request. A failed start still falls back, with one request. Raising `McpUnavailable` again makes two of these tests fail. |
| 4. P2: `close()` stopped the session but left the event-loop thread running | `McpTools` keeps its thread. `close()` ends the session, waits for the session holder, stops the loop, joins the thread, closes the loop and clears both. A second `close()` does nothing. A closed client starts again on its next question. The test runs three start/fetch/close cycles, closing twice each time. Afterwards no `govtools-mcp` thread is alive and each loop is closed. Without the join, the test fails. |

Astra's probes, rerun by hand after the fixes: the three extra-field calls return errors with no requests. The timed-out request raises `ToolError` with one request, and still one after the slow call finishes. After three cycles, no thread is left. The suite has 250 offline tests (`tests/test_mcp.py` now has 30).

## 25. Review response (Astra, step 4 re-review)

Verdict: proceed to step 5. All four step 4 findings are resolved in `3eb2e93`. One demo follow-up, fixed before recording:

| Finding | Fix |
|---|---|
| P2: with `GOVTOOLS_REPLAY` on, a recorded answer looked like a live retrieval (`report_kind: "live"`, `check.status: "not_checked"`, which the guide shows as "live, not cross-checked"), and nothing saved said it came from a recording. Replay also controls only the government source: an invited account still made a model call. | The report shape is unchanged; one flag is added. A `RecordedTransport` marks its evidence `replayed`. The flag travels through the MCP result: it is required, and must be a boolean, or the client refuses the result as malformed. A live report saves `replayed` at the top level and on each citation, and the citation detail reports it. All of it is stored with the report, so it survives reopening. `/api/topic` reports `live_sources.replay`. The test page shows "Recorded USAspending response" on the answer and the opened citation. `docs/API_FOR_LOVABLE.md` tells Adam to show "recorded USAspending response" when the flag is true. It also documents the fully offline rehearsal: `GOVTOOLS_REPLAY=tests/fixtures/usaspending` with the model checkbox cleared (`use_model: false`). The README says the same. |

**Tests.** Replayed answers carry the flag through the real MCP subprocess, in direct mode and after a failed MCP start (in the report, on every citation and in the detail). A report made with replay on is reopened by an app with live sources off; the report is unchanged, still `replayed: true`, with the network blocked. A non-recorded transport gives `replayed: false` through MCP and the direct path. A missing or non-boolean flag in the MCP result is refused. Example 1 in the guide (a real retrieval) shows `replayed: false`, checked against the code. The page tests show the label on a replayed report and not on a new retrieval. Removing each part of the change fails at least one test: the report flag, the transport mark, the MCP relay and the page label. The suite has 256 offline tests.

## 26. Review response (Astra, step 4 review 3: recorded responses)

Verdict: proceed to step 5. `99e28ee` labels new recorded reports. Two small follow-ups before the demo:

| Finding | Fix |
|---|---|
| 1. P2: the guide gave a recorded answer two labels. `replayed: true` meant "recorded USAspending response", while the badge table mapped `not_checked` to "live, not cross-checked". | The badge for `not_checked` is now "Not cross-checked": `check.status` names the cross-check only. `replayed` alone says whether the figures came from a recording or a fresh retrieval. `report_kind: "live"` is described as the report format for USAspending figures, which includes recordings. A test reads the guide and fails if "live, not cross-checked" comes back. |
| 2. P3: a live report saved before the flag existed reopened without it, but its citation detail returned `replayed: false`, which the guide reserves for a real retrieval. | The citation detail now returns the saved value, so a missing flag is `null` (unknown), never `false`. The test page shows the neutral "Saved USAspending response" on the answer and in each citation detail when the flag is not `true` or `false`. The guide tells Adam to do the same. No database migration is needed. The demo examples were all made after `99e28ee`. Any report saved before then should be regenerated rather than shown. |

**Tests.** An older report is saved with the flag removed everywhere. Reopened, it has no flag, and its detail says `replayed: null`. The page shows "Saved USAspending response" on the answer and in all four clicks, and never "recorded". The guide's badge wording is checked. Reverting each fix fails one test: the detail defaulting to `false`, and the page losing either neutral label. The suite has 258 offline tests.

## 27. Build step 5 as built (for review): input guardrails

**What exists now.** `app/guardrails.py` holds the input guardrails from section 10. They run in `POST /api/ask` before the model, the daily model-run budget or any government tool. The extract and live paths are unchanged once a question passes.

1. **Cleaning** (`clean_question`, applied by `AskIn`). The question is normalised with NFKC, then control, invisible-format (zero-width, bidirectional override), private-use and unassigned characters are removed, and whitespace is collapsed. Hidden characters cannot split a word to get past the checks or carry hidden instructions. A question that is empty afterwards gets a 422. The 500-character cap is unchanged.
2. **Topic gate** (`on_topic`), by code, before the model. A question passes if it has a spending or program word, a dollar sign, a year, a state or an Assistance Listing number. Otherwise it is refused with a code-written reason, `model_calls: 0` and a `guardrail` trace step, and no daily run is spent. The gate is deliberately coarse: it stops the assistant from being used as a general chatbot on the project's key ("write me a poem", "capital of France"). Everything else still goes through the interpreter's `topic` field and the scope checks, which already refuse other programs and non-spending questions before any tool runs (`decide`). A reply to a clarification is judged together with the question it answers. All ten evaluation questions pass the gate, and their outcomes are unchanged.
3. **Moderation** (`moderate`, `OpenAIClient.moderate`, model `omni-moderation-latest`, free). It runs only when the model would be used (key set, account invited, model requested), before the daily run is taken.
   - A flagged question is refused with no model call and no run spent. Its text is replaced by `[withheld: declined by the content check]` in the saved report, so it is not stored.
   - If the check cannot run, the question is answered offline. It fails closed for the model: no unchecked text reaches it.
   - Offline runs skip moderation. No text leaves the server, and the keyword interpreter declines unrecognised wording (section 22).
4. **Failed attempts** (`AttemptLimiter`, the sign-in rate limit from section 10). Each key is allowed 5 failures per 15 minutes: one username from one address for sign-in, one account for invite codes. After that the response is 429 with `Retry-After`. A success clears the count. The limiter keeps its state in memory, which is enough for a demo that runs in one process.
5. **Refusal logging.** Each refusal (topic gate, moderation, attempt limit) is logged on the `app.guardrails` logger with its check, the account and the reason. It never logs the question or the password.
6. **Kill switches.** These are unchanged and already tested: `LIVE_SOURCES=off` (extract only, no tool calls) and an empty `OPENAI_API_KEY` or `MODEL_RUNS_PER_DAY=0` (no model calls). `/api/topic` lists the guardrails under `guardrails`.

**Contract changes for Adam** (`docs/API_FOR_LOVABLE.md`, "Guardrails"): 429 is a new error. Model-run traces start with a `guardrail` moderation step, so example 1's trace now has it, checked against a model run. The refusals use the existing `unsupported` shape.

**Tests** (`tests/test_guardrails.py`, 23 tests). They cover:
- **Cleaning.** Hidden characters are removed, and the reference question answers the same with zero-width characters inside it. A question made only of invisible characters gets a 422.
- **Topic gate.** Five off-topic questions are refused with no model call and no budget spent: the next real question is still answered by the model with a daily limit of 1. Each refusal is saved and reopens unchanged, and the log has the check but not the question. The evaluation questions and the clarification replies pass the gate. The gate also applies offline.
- **Moderation.**
  - A flagged question gets no model call, and its text appears nowhere in the database or the log.
  - A flagged question does not spend the daily run.
  - A clean question is moderated, then answered by the model.
  - If the check fails, the question is answered offline.
  - Moderation never runs for `use_model: false`, without a key or for an uninvited account.
  - The OpenAI client reads the moderation result correctly (with a stubbed SDK).
- **Failed attempts.** The window logic is tested with a fake clock. A sixth sign-in is refused even with the right password, while another account is unaffected. The same holds for invite codes. A success clears the count.
- **`/api/topic`** lists the guardrails.

Removing each guardrail fails at least one test: the topic gate fails 6, ignoring a moderation flag fails 2, skipping the cleaning fails 2, removing the sign-in limit fails 1, and sending text to the model when the check is down fails 1. The suite has 281 offline tests. Moderation has not been called against the real endpoint yet. That is a paid-key check for the live run (`python -m pytest -m live`), along with the open item from step 3.

**Not in this step.** The red-team set (section 11) is step 8. Masking individual recipients (the output row of section 10) applies once awards are added (step 7). **[DECIDE]** The course's guardrail list still needs matching to these names (section 13).

## 28. Review response (Astra, step 5 review)

Verdict: fix the moderation path before merging. Both step 4 follow-ups pass.

| Finding | Fix |
|---|---|
| 1. P1: a reply to a clarification was moderated alone, while the model received the whole exchange, including an earlier question asked offline, and a daily run was charged | `assistant.model_message` builds the user text once. `run_question` sends it to the model, and `/api/ask` moderates exactly that text. A test asks the original question offline, then replies with the model on, using a moderator that flags only the earlier text. The moderator saw the whole exchange. The reply is refused with zero completions and no daily run used, and neither the earlier question nor the reply is copied into the refusal. A control with a clean exchange is answered by the model for FY2022 only, and the model's user message equals the moderated text. (Astra's re-review found that the first version of this control ended in a clarification, because its script added FY2023; it now uses a single-year script.) |
| 2. P2: with the daily budget at zero or used up, the question was still sent to the moderation endpoint, and a flagged result replaced the offline answer | The remaining allowance (`model_runs_today` against the limit) is checked before the client is created or moderation runs. The atomic `take_model_run` still runs after a passed check, so a race still falls back offline. Tests cover a limit of 0 and a used-up limit of 1, with a moderator that records any call. Nothing is sent, and the answer comes from the offline interpreter. The guide now lists every case in which nothing goes to OpenAI. It also notes that the offline interpreter can still call the USAspending tools, which receive only the structured scope. |
| 3. P2: a missing or null `flagged` became "not flagged", and an error while creating the client returned HTTP 500 | `OpenAIClient.moderate` passes `flagged` through as sent. `guardrails.moderate` creates the client and calls the check in one `try`. Only an explicit boolean counts. Anything else (null, missing, `"false"`, `0`, no result) is recorded as `"inconclusive result"` and answered offline. So is an exception while creating the client. Tests check each case for an offline answer, zero completions and an unchanged daily count. The real OpenAI SDK is driven through a mocked HTTP transport with `flagged` null and missing, and with a control where `flagged` is true. An opt-in live check (`test_moderation_endpoint_answers_with_an_explicit_result`, free) calls the real endpoint under `python -m pytest -m live`. |
| 4. P2: 422 bodies carry a list in `detail`, which the guide said was a string, and a cross-origin page could not read `Retry-After` | The guide documents `detail[0].msg` for validation errors and keeps the string for every other error. The CORS middleware exposes `Retry-After`. Tests send empty, invisible-only and 501-character questions and get a list with a string message. A 429 for a request with an `Origin` header lists `retry-after` in `Access-Control-Expose-Headers`. |
| 5. P3: under the README's `uvicorn ... --factory` start, refusals (INFO) were not logged | `create_app` calls `guardrails.configure_logging()`. It adds one stderr handler to the `app` logger and sets INFO unless a level was already chosen. Records still propagate, so tests and hosts can capture them. A test runs the app in a fresh Python process with no logging configuration and finds the refusal on stderr, without the question or the password. By hand, under the README's exact command (`uvicorn app.main:create_app --factory`, fictitious account, scratch database), the server log showed the topic-gate refusal and the sign-in lock. It contained neither the question nor any password. |

Removing each fix fails at least one test: 2 for moderating only the reply, 2 for skipping the budget check, 7 for accepting a non-boolean flag, 1 for creating the client outside the `try`, 1 for the missing CORS header, and 1 for the missing logging setup. The suite has 298 offline tests and 4 live tests, which are deselected by default.

## 29. Change: model and limits (2026-12-16)

At the team's request, on branch `model-and-limits` (after PR #3):

- **Model:** the default `OPENAI_MODEL` is `gpt-5.4` (was `gpt-5.4-mini`).
- **Model calls per question:** `MAX_MODEL_CALLS_PER_RUN` defaults to 25 (was 4).
- **Daily model runs:** no limit by default (was 40 per UTC day). `MODEL_RUNS_PER_DAY` is now optional: blank or unset means no limit, a number caps the whole project, and 0 still switches the model off. Runs are still counted. `GET /api/me` returns `model_runs_left_today: null` when there is no limit.
- **Question length:** up to 5000 characters (was 500). `GET /api/topic` reports `guardrails.max_question_chars: 5000`.

The other guardrails are unchanged: cleaning, the topic gate, moderation before every model run, the sign-in and invite lockout, and the live-tool cap of 6 requests per question. Sections 9 and 10 above describe the earlier limits.

## 30. Review response (Astra, model and limits review)

| Finding | Response |
|---|---|
| 1. P2: `scripts/compare_modes.py` still defaulted to `gpt-5.4-mini` and 4 calls, so an evaluation could describe a different configuration from the demo | The script reads the model and call cap from `Settings.from_env()` (as the app does) and prints them once before the results. Blank `OPENAI_MODEL` or `MAX_MODEL_CALLS_PER_RUN` lines now also mean the defaults. Tests cover unset values, blank values and explicit overrides, with no network. Earlier results stay labelled with the model they were run on (`gpt-5.4-mini`, 2026-12-15). |
| 2. P2: Adam's guide still said questions over 500 characters get 422 | The guide says 5000 and tells Adam to read `GET /api/topic` → `guardrails.max_question_chars` for the input limit and counter. A test checks the guide against `MAX_QUESTION_CHARS`. |
| 3. P3: a model repeating a complete totals request was called until the cap (25 calls) | Extract retrieval ends after a tool response that covers every requested year. The 25-call ceiling is unchanged. A normal model run now makes 2 calls (interpret, one tool call) instead of 3. Tests: a repeating model makes 2 calls, coverage built over two calls ends at 3, and a model that never covers every year hits the cap and code fetches the totals. |
| Demo configuration: an existing `.env` keeps the old three values | README upgrade note: remove or update only `OPENAI_MODEL`, `MAX_MODEL_CALLS_PER_RUN` and `MODEL_RUNS_PER_DAY`, then restart the backend. |

Removing each fix fails at least one test: 3 for the retrieval stop, 1 each for the script's model and cap.

## 31. Review response (Astra, model and limits re-review)

| Finding | Response |
|---|---|
| 1. P2: the optional live checks read `OPENAI_MODEL` and `MAX_MODEL_CALLS_PER_RUN` themselves, so a blank value raised an error or sent an empty model name | Both OpenAI checks in `tests/test_live.py` take the client, model and cap from `Settings.from_env()`. An offline test runs both check bodies with a fake client, for blank and overridden values. |
| 2. P3: the fake client stored a reference to the message list, so a test read a tool result the model never received | The fake client stores a copy of the messages at each call. The two-call test asserts that no request contained a tool result. The split-year test checks the third request, which carries the first tool result, for raw amounts. |

Removing each fix fails at least one test.

## 32. Change: grounded explanations (2026-12-16, approved by John)

Brief: `docs/claude-explanations-brief.md` in the main project folder. Branch `grounded-explanations`, from `origin/main` at `549d6bb`. Built for review, then committed after Astra's fifth review.

**What changes.** A researcher can ask why figures are what they are, or ask for them in plain language, and get an explanation grounded in curated EPA pages. Invariant 1 is revised (section 1): the model may write labelled explanation paragraphs, but every figure, direction, comparison and citation marker in them is still code's.

**Request types.** `Interpretation.request_type` is `lookup`, `why`, `explain` or `outcome`. The question's own wording decides when the plan disagrees (`find_request`: outcome first, then why, then explain). A lookup is unchanged and makes no extra model call.

- `outcome` ("Did the increased funding improve water quality?"): unsupported, with a code-written explanation that obligations are commitments and USAspending has no results data.
- `explain` with nothing to explain ("Explain this comparison in plain English" with no report selected and no program or years): a code-written clarification asking which comparison.
- `why` and `explain` with a full scope: answered as a lookup, then the explanation step runs.

**One explanation step** (`app/explain.py`), after the report's figures are validated and before it is saved, for both report kinds. It reuses the run's model client and call counter.

*Steps as revised after Astra's review (section 33):*

1. Facts from the report, by ID (`O1`, `O2` on a live report, `1`, `2` on an extract report, `change` for the comparison). Code writes each as a complete sentence with its amount, citation markers (both operands for `change`) and its verification or cross-check status. The model sees a label for each, with that status and its source, but no amount.
2. Premise check (why requests): the new request's own words are compared with the saved comparison. A contradicted premise gets a code correction; an unclear one (no place named, or both directions) a code question. Neither gets a model explanation.
3. Context: up to 2 curated sources that fit the program and the comparison (`change`, `places` or `program`), through `tools.context`, counted in the question's request budget (6). Excerpts are exact page text; instruction-like passages are dropped.
4. One structured-output call (`EXPLAIN_PROMPT`, `EXPLAIN_SCHEMA`): the model chooses facts and up to 3 excerpts, and writes at most 2 interpretation paragraphs with `refs`.
5. Code writes the `figures` paragraph from the chosen facts and the `agency` paragraph by quoting the chosen excerpts word for word. It checks each interpretation (`paragraph_problems`): references must be chosen facts or excerpts and at least one is required; no placeholder, marker, link, digit, currency, percent, number, size or verification wording; no place, program or other measure outside the report; no causal wording unless it cites a passage approved for exactly this comparison. Then a second model call checks each sentence against what its paragraph cites (section 35; this replaced the word-overlap, direction and negation checks of section 33). A paragraph with any problem is discarded whole; the trace keeps problem codes only.
6. Code adds the limits: obligations are commitments, and (for a why request with no approved reason) that no cause is given.

No curated page currently carries an `explains` entry, so no explanation can yet state a cause. The team adds one only after a person checks that the passage states the reason for that specific change. An entry must name the program, the exact fiscal years, the geography (`national` or the states), the location basis and the comparison type; anything else does not match.

**Guardrails kept.** `use_model: false`, no key, an uninvited account or a used-up daily limit: no OpenAI call; the explanation has code paragraphs and excerpts only. Replay (`GOVTOOLS_REPLAY`) serves recorded pages only. `LIVE_SOURCES=off`: no context is fetched. A model or page failure keeps the validated report.

**Explaining a saved report.** `POST /api/ask` accepts `explain_report_id`. The report must belong to the account (404 otherwise) and must not be combined with `follow_up_to` (400). Code refuses, as a saved unsupported report and before any model run, when the selected report is not answered, when its extract has changed, when it asks about outcomes, or when the request names something the report does not cover: a year, place, program, measure or filter, another location basis, calendar years, nationwide instead of state figures, or combined instead of separate figures (or the reverse). Wording about the reader or the style ("to someone who doesn't know what an obligation is", "in plain English", "what an obligation means") is removed before this check. Moderation checks the selected report's question and the new request together. The figures, citations and saved evidence are copied into a new report (nothing is re-fetched), with `explains_report` set to the selected report's ID, so citation links keep working.

**API.** Reports may carry an optional `explanation` object (Adam's guide, "Explanations"). Older reports and lookups have none.

**Not verified.** One paid gpt-5.4 run (2026-12-16, the nationwide why question) was made with the first design, before Astra's review: 3 model calls; two agency summaries passed, two paragraphs were rejected as unknown references. No paid run has been made with the revised design. The examples in Adam's guide come from scripted model replies run through the real checks. A real model may write interpretations the grounding check rejects; then the explanation keeps the code paragraphs and excerpts.

## 33. Review response (Astra, grounded explanations review)

Review: `docs/Archive/grounded-explanations-review.md` in the main project folder (verdict: hold). The agency paragraph and the figures are now written by code; the model chooses facts and excerpts and writes only a labelled interpretation, which code checks for grounding (section 32, steps 1–6).

| Finding | Response |
|---|---|
| 1. P1: an invented cause or project citing a real excerpt passed as an EPA statement; "not" anywhere exempted a causal sentence | Agency statements are the chosen excerpts quoted word for word by code (`agency`, `by: "code"`); the model never paraphrases the agency. Interpretations must be grounded in what they cite (at least half of each sentence's specific words), may not use negation (code writes every negative conclusion and the no-cause limit), and may use causal wording only with a passage approved for exactly this program, fiscal years, geography, basis and comparison (`approved_reason`). Tests: both invented statements through the API and after reopening; the negation exception; each binding field. |
| 2. P1: "did not commit {1}" with `refs: ["2"]`, and an unreferenced claim about treatment costs, passed | Figures are complete sentences written by code (`figures`), with markers for both operands of a comparison and refs derived from the chosen facts. Model prose may contain no placeholder, figure or negation, must cite at least one chosen fact or excerpt, and must be grounded in it. Tests: both statements rejected, through the API and in unit tests. |
| 3. P1: a linked request for place of performance, calendar year or the nationwide comparison returned the state recipient figures | `scope_change` also compares the location basis, calendar versus fiscal years, nationwide versus state figures, and combined versus separate figures with the saved report, and refuses before moderation or any model run. Control: a linked request restating the same scope is explained. |
| 4. P1: the premise was read from the original and new questions together, so the first-named state and an earlier "rise" decided it | The premise comes from the new request alone (for a reply to a clarification, the reply first, then the original question). A request naming no place, or claiming both directions, gets a code question instead of a model explanation. `cause_supported` is a boolean on every why request, including corrections. Tests: both state orders with both directions, a later "fall" after an earlier "rise", and an unclear subject. |
| 5. P2: the brief's "Explain that comparison to someone who doesn't know what an obligation is", "Explain this result" and "Explain what an obligation means" were refused as new filters | Wording about the reader, style or terms is removed before the scope check, which now uses only explicit filters and unresolved qualifier phrases (not every unknown word). Explain requests are grounded in a short code-written glossary as well as the facts and excerpts. Tests: the brief's exchange with and without a selected report; a named recipient is still refused. |
| 6. P2: the model received no verification or cross-check status | Each fact's label (sent to the model) and code sentence carry its status: "independently verified" or "not independently verified" for the extract; the cross-check result and whether the USAspending response was recorded, saved or retrieved for live figures, plus the source. Interpretations may not claim verification. Tests: verified versus unverified extract, matched and recorded live figures, and an older citation without the recorded flag. |

Also from this round: the paid run's rejected paragraphs (unknown references) cannot recur in the same way, because `change` is now a fact ID the model may choose and cite.

Removing each fix fails at least one test (23 mutations checked).

## 34. Review response (Astra, grounded explanations re-review)

Review: `docs/Archive/grounded-explanations-review-2.md` in the main project folder (verdict: hold).

| Finding | Response |
|---|---|
| 1. P1: free-form interpretation can still state a cause the sources do not give ("accounts for") or reverse a definition ("An obligation is a payment.") while passing the word checks | John chose to keep model prose and add a second model call that checks each sentence (section 35), rather than Astra's suggestion of code-rendered definitions and causes, which would limit explanations to what a glossary and approved passages cover. In the paid run on the section-33 design, both of gpt-5.4's interpretation paragraphs were rejected, so the explanations users saw were already the code-written figures, quoted excerpts and limits. |
| 2. P1: audience and style wording ("for my class", "to someone who…") matched up to the end of the request, so a new state, year or basis written after it slipped past the scope check | The definition and audience phrases are now bounded: each removes only its own clause, never the rest of the request. Tests: each brief phrase followed by a new state, year, basis or recipient is refused; the brief's own wording on its own is still explained. |
| 3. P1: a leading "compared with Texas, why did California…" or a negated claim ("why didn't Texas get more") took the wrong state, or the wrong direction, as the premise | The premise check finds the baseline ("than", "compared with", "relative to", "versus", "against", "exceed", "behind", "below", "above"). With one place named, it is the subject unless it is the baseline; with two, exactly one must be the baseline, or the request gets a code question. Negation in the claim makes the premise unclear instead of reversing it. Tests: both orders with a leading and a trailing baseline, both directions, negated claims over places and over time, and two places with no baseline. |

The full suite passes (439 tests, 4 live tests deselected). Removing each fix for findings 2 and 3 fails at least one test (6 mutations checked).

## 35. Change: a second model call checks the interpretation (2026-12-16, chosen by John)

Responds to section 34, finding 1. Word lists cannot tell a reversed definition or an unstated cause from a faithful sentence, and in the paid run the word-overlap rule rejected every paragraph gpt-5.4 wrote. John chose to keep model prose and have it checked, rather than have code render every sentence.

**How it works.**
1. The writing call is unchanged: the model picks facts and excerpts and writes up to two interpretation paragraphs with refs.
2. Code keeps the checks it can decide exactly (`paragraph_problems`): refs present and chosen; no placeholder, marker, link, digit, number word, size word or verification wording; no place, program or measure outside the report; no causal wording without an approved passage. It drops the word-overlap rule and the direction and negation word lists.
3. If any paragraph passes, one more model call (`check_sentences`, `CHECK_PROMPT`, schema `sentence_check`) receives each paragraph's sentences, split by code, with only the material that paragraph cites: fact labels (with a comparison's two operands), excerpts in full with their approval mark, and the glossary for an explain request. It never sees the request or the amounts. For each sentence it returns a verdict (`supported`, `unsupported` or `contradicted`; "unsupported" when unsure), the words of the cited material that state it, and whether the sentence states a cause.
4. Code keeps a paragraph only if every sentence has a verdict, every verdict is `supported`, each quoted evidence (at least two words) really appears in that paragraph's cited material, and no sentence states a cause without an approved passage. Each sentence needs exactly one verdict; a missing or repeated verdict, in either order, rejects its paragraph (section 37). `cause_supported` is true only for a kept paragraph that states a cause (by the checker or code's word list), which needs an approved passage.
5. Fail closed: if the check call fails, reaches the call cap or does not match its schema, every paragraph is dropped (`not_checked`) and the code paragraphs remain. The trace gains a `check_explanation` step with verdict counts; rejected paragraphs keep problem codes only (`checker_unsupported`, `checker_contradicted`, `checker_no_verdict`, `checker_evidence_not_in_sources`, `cause_not_approved`, `not_checked`).
6. Cost: one more model call per explanation with a paragraph to check (3 for a live why request instead of 2), within the run's cap of 25. The brief asked for one call; this is the change John approved.

**Limits.** The checker is a model, so it can be wrong; code's checks and the evidence quotation are the backstop, and it is told to reject when unsure. Offline tests script the checker, so they show what code does with each verdict, not how well a real model judges. Only a paid run shows that.

**Tests.** The checker sees each paragraph's sentences and only what it cites, without amounts; one unsupported sentence removes only its paragraph; Astra's examples ("accounts for", "An obligation is a payment") pass code's checks and are not shown, through `/api/ask` and after reopening, with the figures kept; evidence not in the sources or a single word is refused; a missing verdict is refused; a check failure, a malformed check reply or the call cap shows no interpretation but keeps the quoted excerpts; nothing that code already rejected is sent to the checker. The full suite passes (451 tests, 4 live tests deselected). Removing each rule fails at least one test (14 mutations checked).

**Paid run (2026-12-16, gpt-5.4, approved by John).** The nationwide why question, with USAspending and the EPA pages replayed: 4 model calls (plan, retrieve, write, check), status `fallback`. The model chose `change`, `1`, `2` and excerpts `X1`, `X2`, `X5`, and wrote two paragraphs. Code rejected the second for a number word ("from one fiscal year to the next"), so only the first went to the checker. That paragraph had two sentences. The checker marked the first supported, quoting the `change` fact. It marked the second unsupported: "The agency pages say this program receives annual federal funds, and they also say the infrastructure law delivers funding for drinking water infrastructure, including funding for the Drinking Water State Revolving Fund." The sentence combines two excerpts, and the prompt asks for evidence "from one passage", which may have pushed the verdict to unsupported. The researcher saw the code figures, the three quoted excerpts and the limits.

**Not verified.** Whether evidence from more than one cited passage would let such a sentence through, and how the checker judges other questions.

## 36. Change: looser interpretation rules (2026-12-16, chosen by John)

John's view after the section-35 paid run: the rules were so tight that explanations were not useful. Every "why" answer said no cause is given, even where the EPA pages plainly describe new funding for the program, and faithful sentences were dropped. With the sentence check in place, code now keeps only the checks that protect something specific and leaves meaning to the checker.

| Rule before | Now |
|---|---|
| No number words ("from one fiscal year to the next" failed) | No digits, currency or percent signs, and no words for amounts (hundred to trillion, percent, half, double, twice and the like). Ordinary words such as "one" are allowed |
| No size words (the model could not repeat EPA's own "largest investment") | Removed; the checker allows a size or direction only when the cited material states it |
| No verification words (check, match, correct, accurate, reliable…) | Only claims that the data was verified, cross-checked, confirmed, audited or certified |
| No outlays, payments or "spent" in why answers | Removed; the checker judges it |
| No place or program outside the report | Allowed where a cited excerpt names it |
| Evidence quoted from one passage | One quotation from each passage the sentence draws on, separated by " \| "; code checks every quotation is in the paragraph's cited material |
| No causal wording without an approved passage | A **possible factor** is allowed: a hedged sentence ("may have contributed", "could be related") in a paragraph that cites an excerpt, which the checker confirms states the factor itself for this program. A cause stated as fact still needs an approved passage. The checker classes each sentence's cause as `none`, `possible` or `asserted`; code rejects `asserted` without an approved passage and `possible` without a cited excerpt |

When a kept paragraph names a possible factor, code's limit reads: "No agency passage approved for this comparison states why …. The possible factor above comes from an agency page; these figures do not show that it is the cause." `cause_supported` stays `false` unless a person approves the passage (`explains` in `govtools/sources.json`).

**What still holds.** Code writes every figure, and the model writes no digit or amount. Agency statements are code-quoted excerpts. Every model sentence must pass the sentence check, and the paragraph is dropped if any sentence fails or the check fails. Premise checks, scope checks and the limits are unchanged.

**Against Astra's earlier reviews.** Review 1 (finding 1) asked for no causal wording without an approved passage. A hedged possible factor goes back on that, on purpose: the checker requires the factor itself to be in the cited excerpt, the wording must say "may", and code labels it as not established by the figures.

**Tests.** A hedged possible factor citing an excerpt is shown, and the limit names it, through `/api/ask` and after reopening. Code enforces the checker's cause reading: an `asserted` cause without an approved passage, and a `possible` factor without a cited excerpt. Evidence from several passages passes, and a quotation not in the sources fails. A place or program named by a cited excerpt passes, and the same sentence without that excerpt fails. Ordinary number words, size words, other measures and plain "checks" now pass code. Amount words, verification claims and an unhedged cause still fail. The full suite passes (460 tests, 4 live tests deselected). Removing each rule fails at least one test (12 mutations checked).

**Paid run (2026-12-16, gpt-5.4, approved by John).** The same nationwide why question, with USAspending and the EPA pages replayed: 4 model calls, status `explained`, `cause_supported: false`. The model chose `change` and excerpts `X1`, `X2`, `X3` (the infrastructure law's water funding, its Drinking Water SRF amount, and the lead service line amount) and wrote two paragraphs. Both passed code; the checker supported both sentences of the first, classing the second as a possible factor with a quotation from each of the three excerpts, and found the second paragraph's sentence unsupported ("those EPA statements suggest the program had more federal support available in this period, which could be related to the rise"). Shown to the researcher: the code figures; the three quoted excerpts; "Nationwide DWSRF obligations were higher in the later year. A possible factor is that EPA says the infrastructure law provides a very large federal investment in water infrastructure, including funding for the Drinking Water State Revolving Fund and a separate amount for lead service line replacement through that fund."; and code's limits, including that the figures do not show the possible factor is the cause.

**Not verified.** Other questions (the two-state comparison, explain requests) with the real checker.

## 37. Review response (Astra, grounded explanations review 3)

Review: `docs/Archive/grounded-explanations-review-3.md` in the main project folder (verdict: hold for findings 1 and 2). Astra keeps the two-call design and possible factors (sections 35 and 36).

| Finding | Response |
|---|---|
| 1. P1: "Why did obligations double?", "…increase by 50%?" and "…rise from FY2023 to FY2022?" passed the premise check on a +82.6% report, and "didn’t" with a curly apostrophe escaped the negation rule | Apostrophes and quotes are straightened before the premise is read. A request that states a size of change (amount words such as double or half, a percent, a dollar sign, or size words such as sharply or slightly), or an explicit "from FY… to FY…" with the later year first, gets a code question that shows the actual change and suggests a request code can check (`premise_reason`); `premise` is `unclear`, the trace adds `premise_reason`, and no model call is made. Code does not try to judge whether a stated size fits. Tests: the three questions on a saved nationwide report and both apostrophes on the Texas and California report, each with zero model calls; control: "Why did obligations rise from FY2022 to FY2023?" is still explained. Also checked: the brief's "doesn’t know" phrase with a curly apostrophe still passes the scope check. |
| 2. P1: a possible factor ("A change in state deadlines may have contributed…") was shown with a quote from the spending comparison only, and the limit called it an agency statement | Quotations are matched within one cited source each: a fact label, an excerpt's passage (titles and other metadata excluded), or the glossary. A possible factor needs at least one quotation from a cited agency excerpt; a cause stated as fact needs one from an approved excerpt. This applies whether the checker or code's cause words find the cause, so a checker that misreads a cause as "none" does not bypass it. A quotation may begin with the ID or heading the checker saw. The checker prompt says causes must be quoted from an excerpt, not the spending facts. Tests through `/api/ask` and after reopening: fact-only evidence and a title are refused; an excerpt quotation and mixed fact and excerpt evidence are shown. Unit tests: the approved-excerpt rule, a quotation spanning two sources, and a cause the checker missed. |
| 3. P2: two verdicts for one sentence ("supported", then "contradicted") published the rejected claim | Each sentence needs exactly one verdict; duplicates in either order reject that paragraph (`checker_duplicate_verdict`), and other paragraphs are kept. The checker prompt asks for exactly one entry per sentence; section 35 is updated. Tests: both orders through `/api/ask`, with the second paragraph still shown. |

The full suite passes (477 tests, 4 live tests deselected). Removing each fix fails at least one test (11 mutations checked; two survived at first, so tests were added for a cause the checker misses).

## 38. Review response (Astra, grounded explanations review 4)

Review: `docs/Archive/grounded-explanations-review-4.md` in the main project folder (verdict: hold for finding 1). All review-3 examples pass.

| Finding | Response |
|---|---|
| 1. P1: "Explain the 50% increase.", "Explain the decline from FY2022 to FY2023." and "Why was FY2023 lower than FY2022?" reached the writer and checker with no premise check | The premise check runs for explain requests as well as why requests. For a comparison over time, a higher/lower claim names years, and the subject year is told from its baseline ("than", "compared with") as places are; when it cannot be told, a why request gets the code question. An explain request that names nothing to compare ("Explain the higher figure") claims nothing to check, and in explain requests "more" and "less" count only before "than", so "in more detail" is not a claim. A stated size needs a number with "%" or "percent" or a dollar sign and number ("Explain the percent change" is neutral). Also found: the scope check refused "Explain this in more detail" and "in less technical words" as new filters; bounded phrases for detail, technical level, "in other words", "more simply" and "step by step" are now removed as style wording. Tests: Astra's four requests on a saved report, each corrected with zero model calls and zero context requests; controls: "Explain this comparison in plain English", "Explain this increase in plain English", "Explain this in more detail, more simply", "Why was FY2023 higher than FY2022?" and a leading "Compared with FY2022" are explained; "more detail" and "less technical" on the two-state report; unit tests for year subjects and baselines. |
| 2. P2: the same possible factor carried the cause warning for "why" but not for "Explain this increase in plain English" | The cause limitation is added whenever a shown paragraph names a possible factor, for either request type; `cause_supported` stays `null` for explain requests. A plain definition with no factor gets only the general limitation. Tests: the explain request with a supported possible factor (and after reopening), and a plain-English explanation without one. |

The full suite passes (489 tests, 4 live tests deselected). Removing each fix fails at least one test (9 mutations checked).

## 39. Review response (Astra, grounded explanations review 5)

Review: `docs/Archive/grounded-explanations-review-5.md` in the main project folder (verdict: ready for PR). Both review-4 findings are resolved.

| Finding | Response |
|---|---|
| 1. P2: "Explain FY2022 in greater detail", "Explain FY2023 in fewer words", "Explain California in greater detail" and "Explain the increase to someone who doesn't know what an obligation is" got an unnecessary premise correction | The scope and premise checks now read the same cleaned text (`without_style` in `app/main.py`): apostrophes straightened, then the bounded definition, audience and style phrases removed. Moderation and the writer still receive the request as asked. Tests: the four examples (and a curly apostrophe) are explained, and the writer receives the original wording; control: "Explain why FY2022 was higher than FY2023." is still corrected with no model call. The tests that refuse a real scope change after a style phrase still pass. |

The full suite passes (495 tests, 4 live tests deselected). Removing each part of the fix fails at least one test (3 mutations checked).

## 40. Lovable guide review (branch `guide-fixes`, after PRs #3–#5; merged as PR #6, numbered after sections 32–39 when merged with grounded explanations)

The guide was checked against real API responses. It now tells Adam to branch on `report_kind` first, lists the fields every new report has, shows every field in its examples, draws a chart only when `chart` has bars, drops the 5–20 s estimate and the build labels. Tests compare the guide with the API.

Astra's review of that commit:

| Finding | Response |
|---|---|
| 1. P2: the topic card called the extract "verified totals", but a missing check or one for another file makes both years unverified | The card shows "Local extract" (`name`, `source.fiscal_years`, `source.retrieved_at_utc`). "Verified" stays on years whose `verified` is true. A test covers the real check, a missing check and a check for another file. |
| 2. P2: in replay mode the card advertised every program and year, but only recorded requests answer | Three card states: live sources off, replay on (recorded responses only, with the two recorded questions offered) and replay off (full range). A test asks the offered questions with recorded responses and checks that New York is declined. |
| 3. P3: the field list guaranteed `report_kind`, which older saved reports lack | The first branching instruction gives `report.report_kind ?? "extract"`, and the field list covers new responses from `POST /api/ask`. |
| 4. P3: `evidence_by` is `null` for clarifications and refusals, and example 1's single model call is not universal | The guide shows attribution only for `"model"` or `"code"`, and says that `mode`, `model_calls` and `trace` tell what happened; an offline run of the same question has `model_calls: 0`. |

Removing each fix fails at least one test.
