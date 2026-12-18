# API handoff for the Lovable frontend

Owner of the frontend: Adam. Owner of the backend: John. The backend runs on the demo laptop at `http://localhost:8000` (start command in the README). Interactive docs: `http://localhost:8000/docs`. The backend test page at `http://localhost:8000/` is a working reference for every call below.

**Rules for the frontend**
- Never put keys in Lovable. The OpenAI key and the invite code live only in the backend `.env`. The user types the invite code; the frontend just forwards it.
- Show figures exactly as the API returns them. Use `total_display` for text and `value` only to size chart bars. Do not round, add or re-compute.
- Send `Authorization: Bearer <token>` on every call after sign-in. Bearer tokens, not cookies.
- Errors come back as `{"detail": "..."}` with 401 (not signed in), 403 (bad invite code), 400 (`follow_up_to` and `explain_report_id` sent together), 404 (not found, including another account's report), 409 (an old report's source extract has since changed) or 429 (too many failed sign-in or invite attempts; the `Retry-After` header, readable from the browser, gives the seconds to wait). Show `detail` to the user.
- **Validation errors (422) are different:** `detail` is a list, such as `{"detail": [{"loc": ["body", "question"], "msg": "Value error, the question is empty once control and invisible characters are removed", ...}]}`. They are sent for an empty question, one made only of invisible or control characters, and one over 5000 characters. Show `detail[0].msg`. For the input limit and a character counter, read `GET /api/topic` → `guardrails.max_question_chars` (5000) rather than hard-coding a number. A frontend can branch on `typeof detail === "string"`.

## Guardrails

These run before the model, the daily model budget or any government tool. The frontend needs nothing new except to show the results.
- **Cleaning.** Invisible and control characters are removed from the question, and the cleaned text is what the report's `question` shows. A question that is empty afterwards gets a 422.
- **Topic gate.** A question with no sign of federal spending (no spending or program word, no year, no state, no Assistance Listing number), such as "Write me a poem", comes back as `status: "unsupported"` with an `unsupported_reason` that says so. It has `model_calls: 0` and a single trace step: `{"step": "guardrail", "check": "topic_gate", "by": "code", "result": "refused"}`. No model run is used.
- **Moderation.** Before any model call, the text the model would receive goes to OpenAI's moderation endpoint, which is free. For a reply to a clarification, that is the whole exchange, including the earlier question. In model runs the trace starts with `{"step": "guardrail", "check": "moderation", ..., "flagged": false}`. A flagged question comes back `unsupported` with no model call and no daily run used. Its `question` and `combined_question` read `"[withheld: declined by the content check]"`, because the text is not saved. If the check cannot run, or its result is not a clear yes or no, the free offline interpreter answers, and `mode_note` says why.
- **When nothing goes to OpenAI.** Moderation runs only when the model would be used. Offline runs send no question text to OpenAI: `use_model: false`, no key, an account without an invite, or a daily model budget that is zero or used up. The offline interpreter can still use the USAspending tools when live sources are on. Those requests carry only the structured scope (program, year, states), never the question text.
- **Failed attempts.** After 5 failed sign-ins for one username (from one address), or 5 wrong invite codes for one account, within 15 minutes, further attempts get 429 until the window passes. A success clears the count.
- `GET /api/topic` lists these under `guardrails`: `max_question_chars`, `topic_gate`, `moderation` (true when a key is set), `failed_attempts_per_15_minutes`.

## Screens and the calls they need

| Screen | Call | Notes |
|---|---|---|
| Sign in | `POST /api/login` `{"username","password"}` → `{"token","username","invited"}` | Demo accounts: `researcher_a` / `demo-pass-a`, `researcher_b` / `demo-pass-b` (fictitious, set in `.env`). |
| Header / account | `GET /api/me` → `{"username","invited","model_configured","model_runs_left_today","max_model_calls_per_run"}` | `model_runs_left_today` is `null` when there is no daily limit (the default); show "Model runs left today" only when it is a number. |
| Invite | `POST /api/invite` `{"code"}` → `{"invited": true}` | Unlocks paid model runs for that account. |
| Topic card | `GET /api/topic` → `{"name","reference_question","source":{...},"live_sources":{...},"guardrails":{...}}` (no sign-in needed) | See "Topic card" below. Pre-fill the question box with `reference_question`. |
| Ask | `POST /api/ask` `{"question", "follow_up_to"?: report_id, "use_model"?: true, "explain_report_id"?: report_id}` → report | See "Report" below. Show a spinner. A model answer or a live answer can take from a few seconds to over a minute: each model call may take up to 60 s, and a live answer makes up to 6 USAspending requests of up to 20 s each. Do not time the request out early. `explain_report_id` asks for an explanation of an answered report (see "Explanations"). |
| History | `GET /api/reports` → `{"reports":[{"report_id","created_at","question","status"}]}` | Only the signed-in account's reports. |
| Open old report | `GET /api/reports/{report_id}` → report | An extract report carries `source_current` (always true on the first answer, rechecked when reopened). If it is false, the data file changed after this report was made: show a notice and offer "Ask again". Its year details return 409. Live reports have no `source_current`. |
| Verify a year | `GET /api/reports/{report_id}/years/{fiscal_year}` → year detail | Call when the user clicks a bar or a citation. Path is given in `citations[].detail_path`. |
| Sign out | `POST /api/logout` | |

### Topic card

Use `live_sources` to say what can be asked. There are three states:

| `live_sources` | What the card says |
|---|---|
| `enabled: false` | Only the local extract can answer: nationwide DWSRF for `source.fiscal_years`. |
| `enabled: true`, `replay: true` | Live figures come from **recorded responses only**. Offer the recorded questions: "Compare DWSRF obligations to recipients in California and Texas in FY2023." and "What were Clean Water State Revolving Fund obligations in FY2023?". Other states and years are declined in this mode. |
| `enabled: true`, `replay: false` | The programs in `live_sources.programs` (DWSRF and CWSRF), fiscal years `live_sources.first_fiscal_year` to `live_sources.last_fiscal_year`, nationwide or by state. |

In every state, show the extract as **"Local extract"**: `name`, `source.fiscal_years` and `source.retrieved_at_utc`. Do not call the extract "verified" on the card. "Verified" belongs only on a year whose `years[].verified` is true in a report, because the independent check can be missing or recorded for another file. When reopening history, use each saved report's own `replayed` flag, not the current `live_sources.replay`.

## Report (`POST /api/ask` response)

**Branch on `report_kind` first.** Every new report from `POST /api/ask` has `report_kind`: `"extract"` or `"live"`. A saved report from before `report_kind` existed has no such field and is an extract report, so read it as `report.report_kind ?? "extract"`. This section, "Year detail" and the first working example describe **extract** reports. Live reports differ in their citations, chart bars and drill-down: see "Live reports" below. Fields every new report from `POST /api/ask` has: `report_id`, `report_kind`, `created_at`, `question` (the cleaned question), `combined_question` (with the earlier question, for a reply to a clarification), `follows_up`, `status`, `answer`, `clarification_question`, `unsupported_reason`, `mode`, `mode_note`, `chart`, `citations`, `trace`, `model_calls`.

**Draw a chart only when `chart` is non-null and `chart.bars` is non-empty.** An extract report that is not answered has a `chart` with no bars. A live report that is not answered, and some answered live reports, have `chart: null`.

Then branch on `status` (extract reports):
- `"answered"`: show `answer` (it contains `[1]`, `[2]` markers that match `citations[].id`), the chart from `chart.bars` (in a live report `chart` can be `null` even when answered; see "Chart bar fields"), and the citations list. Clicking bar *or* citation calls `detail_path`.
- `"needs_clarification"`: show `clarification_question` and a reply box. Send the reply as a new `POST /api/ask` with `follow_up_to` set to this `report_id`.
- `"unsupported"`: show `unsupported_reason`. There are no figures, so no chart.

If the report has an `explanation` object (only "why" and "explain" requests), show it below the answer; see "Explanations". Older reports and lookups have none.

Also show `mode_note` in small text: whether the model or the free offline interpreter answered, and why. `trace` is a "How this answer was produced" panel for the demo: interpretation JSON, plan check, and tool calls. Render `trace` collapsed, as formatted JSON. Extract reports also have `evidence_by`: `"model"` when the model's own tool calls retrieved every year, `"code"` when code retrieved them, and `null` when nothing was retrieved (a clarification or a refusal). Show who retrieved the evidence only when `evidence_by` is `"model"` or `"code"`; show nothing for `null` or a missing field. If `tool_fallback` is true, show a small "tool fallback" tag. Live reports have neither field.

Each extract bar has `verified`. Mark verified bars with ✓ and say "verified against USAspending"; for an unverified bar, show `years[].verification_note`.

## Year detail (`GET .../years/{fy}`)

Show: `reported_total_display`, `rows_sum_display`, a green "reconciles" badge if `reconciles` is true (red otherwise), `verification_note`, `negative_rows`, any `problems`, and a table of `rows` with columns `action_date`, `transaction_key` (link to `award_url`), `recipient`, `state`, `modification`, `obligation` (string with sign, so negative values are deobligations; colour them red). FY2022 has 203 rows and FY2023 has 378, so a scrollable table or pagination in the UI is fine.

## One working example: an extract report (recorded from the running backend, 2026-12-15; wording and fields updated since)

```http
POST /api/login
{"username": "researcher_a", "password": "demo-pass-a"}

200 {"token": "6q9w...Uff8", "username": "researcher_a", "invited": false}
```

```http
POST /api/ask
Authorization: Bearer 6q9w...Uff8
{"question": "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"}

200
{
  "report_id": "ec0b491c82c14d4e",
  "report_kind": "extract",
  "created_at": "2026-12-15T21:04:37+00:00",
  "question": "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?",
  "combined_question": "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?",
  "follows_up": null,
  "status": "answered",
  "answer": "Federal obligations for the Drinking Water State Revolving Fund (DWSRF), Assistance Listing 66.468, were $3,139,360,952.00 in FY2022 [1] and $5,733,901,617.00 in FY2023 [2]. The change was +$2,594,540,665.00 (+82.6%) from FY2022 to FY2023. Totals are net of deobligations (negative transactions), which are included.",
  "clarification_question": null,
  "unsupported_reason": null,
  "mode": "offline",
  "mode_note": "No OPENAI_API_KEY is set on the backend, so the free offline interpreter answered.",
  "years": [
    {"fiscal_year": 2022, "label": "FY2022", "total": "3139360952.00", "total_display": "$3,139,360,952.00",
     "row_count": 203, "negative_rows": 6, "verified": true,
     "verification_note": "Matches the USAspending spending_over_time total (to the cent) and transaction count for FY2022, checked 2026-12-15T00:10:28+00:00.",
     "problems": [], "citation_id": 1},
    {"fiscal_year": 2023, "label": "FY2023", "total": "5733901617.00", "total_display": "$5,733,901,617.00",
     "row_count": 378, "negative_rows": 2, "verified": true, "...": "..."}
  ],
  "chart": {"type": "bar", "x_label": "Fiscal year", "y_label": "Obligations (USD)",
            "bars": [{"label": "FY2022", "fiscal_year": 2022, "value": 3139360952.0, "total": "3139360952.00", "verified": true},
                     {"label": "FY2023", "fiscal_year": 2023, "value": 5733901617.0, "total": "5733901617.00", "verified": true}]},
  "citations": [
    {"id": 1, "fiscal_year": 2022,
     "text": "USAspending.gov prime assistance transactions, Assistance Listing 66.468, action dates 2021-10-01 to 2022-09-30, retrieved 2026-12-15; 203 transactions.",
     "detail_path": "/api/reports/ec0b491c82c14d4e/years/2022"},
    {"id": 2, "fiscal_year": 2023, "text": "...", "detail_path": "/api/reports/ec0b491c82c14d4e/years/2023"}
  ],
  "source": {"publisher": "USAspending.gov (U.S. Department of the Treasury)", "assistance_listing": "66.468",
             "retrieved_at_utc": "2026-12-15T00:09:20+00:00", "...": "..."},
  "trace": [{"step": "interpret", "...": "..."}, {"step": "decide"}, {"step": "tool_call"}, {"step": "write"}],
  "source_current": true,
  "evidence_by": "code",
  "tool_fallback": false,
  "model_calls": 0
}
```

```http
GET /api/reports/ec0b491c82c14d4e/years/2022
Authorization: Bearer 6q9w...Uff8

200
{
  "fiscal_year": 2022, "label": "FY2022",
  "reported_total": "3139360952.00", "reported_total_display": "$3,139,360,952.00",
  "rows_sum": "3139360952.00", "rows_sum_display": "$3,139,360,952.00",
  "reconciles": true, "row_count": 203, "negative_rows": 6, "verified": true,
  "verification_note": "Matches the USAspending spending_over_time total (to the cent) and transaction count for FY2022, checked 2026-12-15T00:10:28+00:00.",
  "problems": [],
  "rows": [
    {"transaction_key": "6800_98T10701_-NONE-_66.468_2", "award_key": "ASST_NON_98T10701_068", "award_id": "98T10701",
     "modification": "2", "action_date": "2021-10-04", "fiscal_year": 2022, "obligation": "0.00",
     "action_type": "Continuation", "recipient": "STATE OF CALIFORNIA WATER RESOURCES CONTROL BOARD", "state": "CA",
     "description": "THIS AGREEMENT IS FOR A CAPITALIZATION GRANT ...",
     "award_url": "https://www.usaspending.gov/award/ASST_NON_98T10701_068/"}
  ]
}
```

## Live reports

`POST /api/ask` returns a live report for questions the local extract does not cover, and `GET /api/reports/{id}` reopens it (design: `docs/expansion_plan.md` sections 3–6). Examples 1, 3 and 4 are checked against the code by `tests/test_live_reports.py`, and `tests/test_live_api.py` checks that asking example 1's question through `POST /api/ask` returns the same fields, `answer`, `request_plan`, `observations`, `comparison`, `chart` and `trace`. **Adam: tell John if a field name or a screen behaviour below does not work for the frontend.**

**Which questions get a live report.** The nationwide DWSRF totals for FY2022 and FY2023 still come from the local extract (an extract report, unchanged). A question the extract does not cover goes to USAspending and returns a live report, if it asks for obligations of the DWSRF (66.468) or the CWSRF (66.458) for whole federal fiscal years from FY2008 to the last completed year, nationwide or for named states. A question that would need more than 6 requests, or anything else (quarters, months, breakdowns, outlays, other programs), is declined as today, with `report_kind: "extract"` and no figures. `GET /api/topic` now includes `live_sources`: `enabled`, `replay` (true when the backend answers only from recorded responses), `programs`, `first_fiscal_year`, `last_fiscal_year`, `max_requests_per_question`.

**Follow-ups.** `follow_up_to` joins the new question to the earlier one only when the earlier report asked for clarification (`status: "needs_clarification"`). Any other report's ID is accepted, but the new question is then read on its own.

**When a USAspending request fails** (timeout, error, refused response), the whole report comes back with `report_kind: "live"`, `status: "unsupported"`, `unsupported_reason` naming the scope that failed, `request_plan` filled in, and `observations`, `citations` empty, `chart` and `comparison` `null`. No figure is shown, even if the other requests succeeded. `trace` shows each request's result.

**Recorded responses (`replayed`).** For an offline demo the backend can answer live questions from recorded USAspending responses instead of the network (`GOVTOOLS_REPLAY`, see the README). Such a report is still `report_kind: "live"` with the same fields, and its checks can still say `not_checked`. What tells you it is a recording is **`replayed: true`**, saved with the report: at the top level, on each citation (`citations[].replayed`) and in the citation detail (`replayed`). When it is true, show **"recorded USAspending response"** next to the answer and in the citation detail, instead of implying a fresh retrieval. It stays true when the report is reopened, even after replay is switched off. A real retrieval has `replayed: false`, as in example 1. A live report saved before this flag existed has no `replayed` field, and its citation detail returns `replayed: null`: whether it was a recording is unknown, so show the neutral **"Saved USAspending response"**, never "recorded" or a fresh-retrieval label. The badge (`check.status`) is separate and says only whether the figure was cross-checked. Replay covers the government source only. For a fully offline rehearsal, also send `use_model: false` (untick the model checkbox), so no model call is made.

### What changes for the frontend

- **Every report gets `report_kind`.** It is `"extract"` (today's reports) or `"live"`, the report format for figures from the USAspending API. A `"live"` report can come from a fresh request or from a recorded response; `replayed` says which (see "Recorded responses" above). A saved report **without** `report_kind` is an old extract report: treat it as `"extract"`.
- **Extract reports are unchanged.** `years`, `chart`, `citations[].id` (a number), `source`, `source_current` and the year-detail route all work exactly as described above.
- **Live reports have no `years`, `source`, `source_current` or year-detail route.** Never show the "the data file changed" notice for a live report. Its evidence is saved with the report, so it does not depend on the local file.
- **Live reports add `observations`.** There is one observation per figure, each with its own `citation_id` (a string such as `"C1"`). The answer's markers (`[C1]`, `[C2]`) match `citations[].citation_id`.
- **Chart bars carry `observation_id`.** When a bar is clicked, find the observation with that ID, then the citation with that observation's `citation_id`, and call its `detail_path`. **Never look up a live citation by year:** two bars can have the same year. Even when the report is answered, check whether `chart` is present and non-null before reading `chart.bars`. When both place and year vary (or two programs are asked for), show the answer, observations and citations without a chart.
- **The backend formats every number.** Show the `*_display` strings exactly as sent. Do no arithmetic and no number formatting in the frontend. Use `chart.bars[].amount_display` for bar labels and tooltips, and `value` only to size the bars. Show `comparison.percent_change_display` as it is: it already ends in `%`, so do not add a percent sign or reformat it. See "Chart bar fields" and "Comparison fields" below.
- **The badge comes from `observations[].check.status`.** "Verified" stays reserved for extract reports.

| `check.status` | Show |
|---|---|
| `matched` | "cross-checked" with `check.note`, for example: matches the dated extract |
| `not_checked` | "Not cross-checked" |
| `incomplete` | "cross-check incomplete" with `check.note` |
| `mismatch` | The figure is withheld: its `amount` is `null`. **The whole report comes back as `status: "unsupported"`**, with `unsupported_reason` saying which check failed, `answer`, `chart` and `comparison` set to `null`, and no figure in any text. Show the reason and the citation links only. **Do not list the observations or their amounts**: the other figure in a withheld comparison is still in `observations` for inspection, and showing it would contradict "no figures are shown". A "show the failed check" link opens the citation detail, where the saved evidence is shown on request. |

| Screen | Call | Live-report behaviour |
|---|---|---|
| Ask | `POST /api/ask` (unchanged request) | Branch on `report_kind`, then on `status` as today. |
| Open old report | `GET /api/reports/{report_id}` | Returns the saved report exactly as it was first returned. `source_current` is only present when `report_kind` is `"extract"`. |
| Open a citation | `GET /api/reports/{report_id}/citations/{citation_id}` → citation detail | New. Path is in `citations[].detail_path`. Shows the saved request, its retrieval time and the result rows used. Reads only saved data, never the network. |
| Errors | as today | 404 for another account's report or an unknown citation. Live reports never return 409. |

### Observation fields

| Field | Meaning |
|---|---|
| `observation_id` | `"O1"`, `"O2"`, … unique within the report |
| `scope` | What the figure measures: `program` (`assistance_listings`, `name`), `agency` (or `null`), `measure` (`"obligations"`), `period` (`fiscal_year`, `quarter`, `month`; `null` when not used), `geography` (`basis`: `"recipient_location"`, `"place_of_performance"` or `"national"`; `states`: postal codes), `other_filters` |
| `scope_label` | The same scope as one line of text. Show it as the bar's tooltip and in the citation list. |
| `amount`, `amount_display` | Exact string and display string, as today. `null` when withheld. |
| `source_label` | Short source line for small text |
| `citation_id` | The citation that produced this figure |
| `check` | `status` (table above), `compared_with`, `note` |

### Chart bar fields (`chart.bars[]`, live reports)

| Field | Type | Meaning |
|---|---|---|
| `label` | string | The bar's category: a fiscal year (`"FY2023"`) or a place (`"California"`) |
| `observation_id` | string | The observation this bar shows. Use it to find the citation and to drill down. |
| `value` | number | For sizing the bar only. Never show it as text. |
| `amount` | string | Exact amount, as in the observation |
| `amount_display` | string | The observation's `amount_display`, copied as is (`"$313,116,922.00"`). Use it for the bar's label and tooltip. |
| `check_status` | string | The observation's `check.status` |

A live chart is only built for an answered report, so its bars never carry a withheld amount. Even when the report is answered, check whether `chart` is present and non-null before reading `chart.bars`. When both place and year vary (or two programs are asked for), show the answer, observations and citations without a chart. For example, DWSRF obligations to recipients in California and Texas in FY2020 and FY2021 returns four observations and `chart: null`, because bars labelled by year or by place alone could not be told apart. Extract-report bars (`fiscal_year`, `total`, `verified`) are unchanged and have no `amount_display`.

### Comparison fields (`comparison`, live reports)

`comparison` is `null` unless the question compares two figures.

| Field | Type | Meaning |
|---|---|---|
| `type` | string | `"between_places"` or `"over_time"` |
| `from`, `to` | string | Observation IDs: the earlier year or the first place is `from` |
| `direction` | string | `"higher"`, `"lower"`, `"equal"` (places); `"rose"`, `"fell"`, `"unchanged"` (years) |
| `difference`, `difference_display` | string | Absolute difference, exact and formatted; zero when the amounts are equal (`"0.00"`, `"$0.00"`). Use `direction` to tell an increase from a decrease. |
| `percent_change` | string or `null` | Over time only: the change in percent, to one decimal place, with no `%` (`"50.0"`, `"-75.0"`, `"0.0"`). `null` when the starting amount is zero or negative. |
| `percent_change_display` | string or `null` | Over time only: `percent_change` followed by `%` (`"50.0%"`, `"-75.0%"`, `"0.0%"`). `null` exactly when `percent_change` is `null`. Show it as it is. |

A comparison between places has no percentage fields at all.

### Reports saved before these display fields

`chart.bars[].amount_display` and `comparison.percent_change_display` were added on 2026-12-16. A saved report keeps the fields it was saved with, so an older live report opened with `GET /api/reports/{id}` may not have them:

- **A bar without `amount_display`:** show the `amount_display` of the observation with the bar's `observation_id`.
- **A comparison without `percent_change_display`:** show no separate percentage. The answer sentence already includes it when there is one.

### Example 1: ask (live, two states compared in one year)

The figures below come from real USAspending responses recorded on 2026-12-16 03:28 UTC, using the request bodies shown in example 3. They equal the dated extract's recipient-state totals: California 21 transactions, Texas 6. Report IDs and tokens are illustrative. Live figures can change when USAspending revises records.

```http
POST /api/ask
Authorization: Bearer 6q9w...Uff8
{"question": "Compare DWSRF obligations to recipients in California and Texas in FY2023."}

200
{
  "report_id": "a41d7e0c93b25f18",
  "report_kind": "live",
  "created_at": "2026-12-16T03:28:09+00:00",
  "question": "Compare DWSRF obligations to recipients in California and Texas in FY2023.",
  "combined_question": "Compare DWSRF obligations to recipients in California and Texas in FY2023.",
  "follows_up": null,
  "status": "answered",
  "answer": "Federal obligations for the Drinking Water State Revolving Fund (DWSRF), Assistance Listing 66.468, to recipients in California were $313,116,922.00 in FY2023 [C1]. To recipients in Texas they were $477,261,000.00 in FY2023 [C2]. In FY2023, obligations to recipients in Texas were higher than to recipients in California by $164,144,078.00.",
  "clarification_question": null,
  "unsupported_reason": null,
  "mode": "model",
  "mode_note": "Answered with gpt-5.4, capped at 25 calls.",
  "request_plan": {
    "operation": "compare_places",
    "required_scopes": [
      {"program": {"assistance_listings": ["66.468"], "name": "Drinking Water State Revolving Fund (DWSRF)"}, "agency": null,
       "measure": "obligations", "period": {"fiscal_year": 2023, "quarter": null, "month": null},
       "geography": {"basis": "recipient_location", "states": ["CA"]}, "other_filters": []},
      {"program": {"assistance_listings": ["66.468"], "name": "Drinking Water State Revolving Fund (DWSRF)"}, "agency": null,
       "measure": "obligations", "period": {"fiscal_year": 2023, "quarter": null, "month": null},
       "geography": {"basis": "recipient_location", "states": ["TX"]}, "other_filters": []}
    ]
  },
  "observations": [
    {
      "observation_id": "O1",
      "scope": {
        "program": {"assistance_listings": ["66.468"], "name": "Drinking Water State Revolving Fund (DWSRF)"},
        "agency": null,
        "measure": "obligations",
        "period": {"fiscal_year": 2023, "quarter": null, "month": null},
        "geography": {"basis": "recipient_location", "states": ["CA"]},
        "other_filters": []
      },
      "scope_label": "DWSRF (66.468) obligations, recipients located in California, FY2023",
      "amount": "313116922.00",
      "amount_display": "$313,116,922.00",
      "source_label": "USAspending.gov API, spending over time, retrieved 2026-12-16",
      "citation_id": "C1",
      "check": {"status": "matched",
                "compared_with": "dated DWSRF extract (retrieved 2026-12-15, SHA-256 a120c9ff…), recipient state CA, FY2023",
                "note": "Matches the dated extract's 21 California transactions to the cent."}
    },
    {
      "observation_id": "O2",
      "scope": {
        "program": {"assistance_listings": ["66.468"], "name": "Drinking Water State Revolving Fund (DWSRF)"},
        "agency": null,
        "measure": "obligations",
        "period": {"fiscal_year": 2023, "quarter": null, "month": null},
        "geography": {"basis": "recipient_location", "states": ["TX"]},
        "other_filters": []
      },
      "scope_label": "DWSRF (66.468) obligations, recipients located in Texas, FY2023",
      "amount": "477261000.00",
      "amount_display": "$477,261,000.00",
      "source_label": "USAspending.gov API, spending over time, retrieved 2026-12-16",
      "citation_id": "C2",
      "check": {"status": "matched",
                "compared_with": "dated DWSRF extract (retrieved 2026-12-15, SHA-256 a120c9ff…), recipient state TX, FY2023",
                "note": "Matches the dated extract's 6 Texas transactions to the cent."}
    }
  ],
  "comparison": {
    "type": "between_places",
    "from": "O1",
    "to": "O2",
    "direction": "higher",
    "difference": "164144078.00",
    "difference_display": "$164,144,078.00"
  },
  "chart": {
    "type": "bar",
    "x_label": "Recipient state (FY2023)",
    "y_label": "Obligations (USD)",
    "bars": [
      {"label": "California", "observation_id": "O1", "value": 313116922.0, "amount": "313116922.00", "amount_display": "$313,116,922.00", "check_status": "matched"},
      {"label": "Texas", "observation_id": "O2", "value": 477261000.0, "amount": "477261000.00", "amount_display": "$477,261,000.00", "check_status": "matched"}
    ]
  },
  "citations": [
    {"citation_id": "C1",
     "text": "USAspending.gov API, POST /api/v2/search/spending_over_time/, Assistance Listing 66.468, recipients located in CA, action dates 2022-10-01 to 2023-09-30, transaction level, retrieved 2026-12-16 03:28 UTC.",
     "detail_path": "/api/reports/a41d7e0c93b25f18/citations/C1", "replayed": false},
    {"citation_id": "C2",
     "text": "USAspending.gov API, POST /api/v2/search/spending_over_time/, Assistance Listing 66.468, recipients located in TX, action dates 2022-10-01 to 2023-09-30, transaction level, retrieved 2026-12-16 03:28 UTC.",
     "detail_path": "/api/reports/a41d7e0c93b25f18/citations/C2", "replayed": false}
  ],
  "trace": [
    {"step": "guardrail", "check": "moderation", "by": "OpenAI moderation", "flagged": false, "categories": []},
    {"step": "interpret", "technique": "structured output + clarification prompt", "by": "model", "interpretation": "..."},
    {"step": "check_plan", "by": "code", "added_from_question": [], "conflicts": []},
    {"step": "decide", "by": "code", "status": "answered", "fiscal_years": [2023], "route": "live"},
    {"step": "tool_call", "technique": "government API tool (govtools MCP server)", "by": "code", "tool": "get_obligations",
     "arguments": {"scope": "DWSRF (66.468) obligations, recipients located in California, FY2023"}, "via": "mcp",
     "result": {"retrieved": true, "citation_id": "C1", "retrieved_at_utc": "2026-12-16T03:28:05Z",
                "response_sha256": "15507ca749e82e8f2f63aa3ec6353d4a3a9b7ea1271b812959bded5cb832b688"}},
    {"step": "tool_call", "technique": "government API tool (govtools MCP server)", "by": "code", "tool": "get_obligations",
     "arguments": {"scope": "DWSRF (66.468) obligations, recipients located in Texas, FY2023"}, "via": "mcp",
     "result": {"retrieved": true, "citation_id": "C2", "retrieved_at_utc": "2026-12-16T03:28:05Z",
                "response_sha256": "4083af2537877a768d117fa1e0a55b865272f6f9b9f842bdcef6ec78f01cc2f7"}}
  ],
  "model_calls": 1,
  "tool_calls": 2,
  "max_tool_calls": 6,
  "replayed": false
}
```

Notes for Adam:
- **Who did what (`trace`).** Read what actually happened from `mode`, `model_calls` and `trace`; example 1 is one model run. In it the model makes one call, to interpret the question (`interpret`, its fields shortened to `"..."` here). Python checks that interpretation against the question (`check_plan`), decides the route (`decide`), and makes one USAspending request per required figure (`tool_call`, `"by": "code"`), through our MCP server (`"via": "mcp"`). If the MCP server cannot start, the same tools run in-process and `via` says `"direct (MCP unavailable: ...)"`. The model does not call the live tools, and it writes no text. With `use_model: false`, or whenever the offline interpreter answers, the same question has `model_calls: 0` and an `interpret` step `"by": "code"`. Model tool calling is shown by extract answers (`get_fiscal_year_totals`, `"by": "model"`).
- The two bars are separate requests, one per state. A question for "California and Texas **combined**" returns one observation with `"states": ["CA", "TX"]` ($790,377,922.00 on the same date) and one bar. It never appears as a third bar beside the two states.
- `request_plan` records what was asked before anything was fetched: the operation (`values`, `compare_places`, `compare_years` or `combined`) and one scope per required figure. Two states in one fiscal year are `compare_places`, and two fiscal years for one place are `compare_years`, whether or not the question says "compare", so the answer includes the comparison; `combined` is used only when the question asks for the states added together. If the model read the operation differently but the same figures are needed, code uses this reading and lists it in the `check_plan` step's `added_from_question` (for example `"operation: compare_years (plan said values; same figures)"`). A disagreement about combined versus separate figures is not resolved: the researcher is asked to restate the question. A comparison with one side missing ("Were DWSRF obligations higher in FY2023?") gets a clarifying question asking for the other side, before anything is fetched. Separate state figures follow the order the question names the states. Each scope has exactly one period. It is for the "How this answer was produced" panel. The frontend does not need to read it.
- `comparison.direction` is `"higher"`, `"lower"` or `"equal"` between places, and `"rose"`, `"fell"` or `"unchanged"` between years. The answer sentence already says it, so the field is only for styling. Over time, `comparison` also has `percent_change` and `percent_change_display` (see "Comparison fields" and example 4). Both are `null` when the starting amount is zero or negative, because no percentage is meaningful then.
- `clarification_question`, when present, is now written by the backend from a fixed template. Show it exactly as today.

### Example 2: reopen the same report

```http
GET /api/reports/a41d7e0c93b25f18
Authorization: Bearer 6q9w...Uff8

200
```

The body is the saved report from example 1, unchanged, field for field: same `report_kind`, `answer`, `observations`, `comparison`, `chart`, `citations` and `trace`. It has no `source_current` field, because that applies only to extract reports. Replacing the local data file does not change a live report. Another account gets `404 {"detail": "No such report for this account."}`.

### Example 3: open citation C1

```http
GET /api/reports/a41d7e0c93b25f18/citations/C1
Authorization: Bearer 6q9w...Uff8

200
{
  "report_id": "a41d7e0c93b25f18",
  "citation_id": "C1",
  "observation_ids": ["O1"],
  "endpoint": "https://api.usaspending.gov/api/v2/search/spending_over_time/",
  "method": "POST",
  "request_body": {
    "group": "fiscal_year",
    "filters": {
      "program_numbers": ["66.468"],
      "time_period": [{"start_date": "2022-10-01", "end_date": "2023-09-30"}],
      "recipient_locations": [{"country": "USA", "state": "CA"}]
    }
  },
  "retrieved_at_utc": "2026-12-16T03:28:05Z",
  "response_sha256": "15507ca749e82e8f2f63aa3ec6353d4a3a9b7ea1271b812959bded5cb832b688",
  "replayed": false,
  "spending_level": "transactions",
  "result_rows_used": [
    {"time_period": {"fiscal_year": "2023"}, "aggregated_amount": "313116922.00", "Grant_Obligations": "313116922.00"}
  ],
  "observations": [
    {"observation_id": "O1", "scope_label": "DWSRF (66.468) obligations, recipients located in California, FY2023",
     "amount": "313116922.00", "amount_display": "$313,116,922.00"}
  ],
  "check": {"status": "matched",
            "compared_with": "dated DWSRF extract (retrieved 2026-12-15, SHA-256 a120c9ff…), recipient state CA, FY2023",
            "note": "Matches the dated extract's 21 California transactions to the cent."},
  "reproduce": "POST request_body to endpoint. USAspending revises past records, so a new request may return a different amount.",
  "response_messages": [
    "For searches, time period start and end dates are currently limited to an earliest date of 2007-10-01. …",
    "The 'subawards' field will be deprecated in the future. …",
    "You may see additional month, quarter and year results when searching for Awards or Subawards. …"
  ]
}
```

Show: `scope_label`, the `amount_display`, the check badge and note, `retrieved_at_utc`, and the `request_body` as formatted JSON under a "How to reproduce" heading. Citation C2 is the same, with `"state": "TX"`, $477,261,000.00 and `response_sha256` `4083af2537877a768d117fa1e0a55b865272f6f9b9f842bdcef6ec78f01cc2f7`.

### Example 4: change over time (the `comparison` and `chart` of a live report)

A question such as "How did DWSRF obligations for work performed in North Dakota change from FY2022 to FY2023?" returns a live report shaped like example 1, with `operation: "compare_years"`. **The amounts below are illustrative, not real USAspending figures.** They show the field formats, and `tests/test_live_reports.py` checks that the code builds exactly this `comparison` and `chart` from those amounts. Its answer ends: "From FY2022 to FY2023, obligations rose by $20,000,000.00 (50.0%)."

```json
{
  "comparison": {
    "type": "over_time",
    "from": "O1",
    "to": "O2",
    "direction": "rose",
    "difference": "20000000.00",
    "difference_display": "$20,000,000.00",
    "percent_change": "50.0",
    "percent_change_display": "50.0%"
  },
  "chart": {
    "type": "bar",
    "x_label": "Fiscal year (for work performed in North Dakota)",
    "y_label": "Obligations (USD)",
    "bars": [
      {"label": "FY2022", "observation_id": "O1", "value": 40000000.0, "amount": "40000000.00", "amount_display": "$40,000,000.00", "check_status": "not_checked"},
      {"label": "FY2023", "observation_id": "O2", "value": 60000000.0, "amount": "60000000.00", "amount_display": "$60,000,000.00", "check_status": "not_checked"}
    ]
  }
}
```

A fall from $40,000,000.00 to $10,000,000.00 gives `"percent_change": "-75.0"` and `"percent_change_display": "-75.0%"`. No change gives `"0.0"` and `"0.0%"`. A start of zero or below gives `null` for both.

**Backend notes, not for the frontend:**
- USAspending returns amounts as JSON numbers (`313116922.0`). The backend parses them with `parse_float=Decimal` and stores exact strings. The full raw response is saved in the `evidence` table, and `response_sha256` is the hash of those saved bytes.
- `response_messages` are USAspending's general notices, copied as returned and shortened here.

## Explanations

A researcher can ask **why** figures are what they are ("Why were DWSRF obligations to recipients in Texas higher than California in FY2023?") or ask for them **in plain English**. The report then carries an optional **`explanation`** object next to the usual answer. The figures, chart and citations are exactly as before. Design: `docs/expansion_plan.md` section 8.

**Which reports have it.** Only answered reports for a "why" or "explain" request. Lookups, clarifications, refusals and every report saved before this change have no `explanation` field. Treat a missing field and `null` the same way: show nothing.

**Model calls.** In model mode an explanation uses up to two more model calls, counted in `model_calls` and the run's cap of 25: one writes the interpretation, and one checks each of its sentences. The check is skipped when code has already rejected every paragraph.

**Explain an existing report.** Add an **Explain** button to an answered report. It sends a new `POST /api/ask` with `explain_report_id`:

```http
POST /api/ask
{"question": "Explain this in plain English.", "explain_report_id": "9f3c0a1b2d4e5f60", "use_model": true}
```

The response is a **new report** (new `report_id`) with the same figures, chart and citations as the selected one, plus `explains_report` (the selected report's ID) and the `explanation`. Nothing is fetched again from USAspending, and its citation links (`citations[].detail_path`) work like any other report's. It appears in History like any other report.
- Wording about the reader or the style is fine: "Explain that comparison to someone who doesn't know what an obligation is", "Explain this result", "Explain what an obligation means", "Explain this in more detail".
- 404: the report does not exist or belongs to another account. 400: `explain_report_id` sent together with `follow_up_to`.
- `status: "unsupported"` with a code-written `unsupported_reason` (and no model run used) when the selected report was not answered, when its extract has changed since (`source_current: false`), when the request asks whether the money improved anything, or when it names something the report does not cover: another year, place, program or measure, a filter, place of performance instead of recipient location (or the reverse), calendar years, nationwide instead of state figures, or a combined total instead of separate figures (or the reverse). Offer "Ask as a new question" for these.
- Without a selected report, "Explain this comparison in plain English" comes back `needs_clarification`, asking which comparison.
- "Did the increased funding improve water quality?" comes back `unsupported`: obligations are commitments and cannot show results.

**Fields of `explanation`**

| Field | Meaning |
|---|---|
| `request` | `"why"` or `"explain"` |
| `status` | `"explained"`: at least one model interpretation passed the checks. `"fallback"`: only code-written paragraphs (offline, model or page failure, every model paragraph rejected by code or by the sentence check, the check itself failed, or a premise that was wrong or unclear) |
| `by` | `"model"` if any paragraph is model-written, otherwise `"code"` |
| `cause_supported` | For `why`: `true` only when a cited agency passage approved for exactly this comparison states the reason (none is approved yet), otherwise `false`. A model paragraph may still name a *possible* factor ("may have contributed") when `cause_supported` is `false`. `null` for `explain` |
| `paragraphs[]` | In display order: `kind`, `label` (show it above the paragraph), `by` (`"model"` or `"code"`), `text`, `refs` |
| `excerpts[]` | Every passage retrieved from curated EPA pages: `excerpt_id` (`X1`…), `source_id`, `agency`, `title`, `url`, `retrieved_at_utc`, `response_sha256`, `replayed`, `text`, `states_reason` |
| `source_requests` | How many curated pages were requested (at most 2, counted in the question's 6 requests) |
| `note` | Code-written notes, or `null` |

**Paragraph kinds**

| `kind` | Written by | What it is |
|---|---|---|
| `correction` | code | For a why or an explain request: the question's premise is wrong ("Explain the decline" when obligations rose, "Why was FY2023 lower than FY2022?") or unclear, states a size of change ("doubled", "by 50%", "sharply"), or reads the years backwards ("from FY2023 to FY2022"). It states the actual comparison and asks the researcher to rephrase. A correction skips the explanation calls (writer and sentence check) and EPA context retrieval, and no other explanation follows except the limits. On a selected report it makes no model call; a new question may already have used a planning call and spending requests to get the figures it corrects against |
| `figures` | code | The figures the explanation discusses, each as a complete sentence with its amount, citation markers (both sides of a comparison) and verification or cross-check status |
| `agency` | code | The agency excerpts the model chose as relevant, quoted word for word with agency, page title and date. The model does not paraphrase the agency |
| `interpretation` | model | A short plain-English reading, checked twice. Code checks that it cites the chosen facts or excerpts, has no digits, amounts or amount words, does not claim the data was verified, and names another place or program only where a cited excerpt does. It may name a possible factor in hedged words ("may have contributed") only when the checker quotes the cited agency excerpt that describes it, and states a cause as fact only with an approved passage. Then a second model call checks each sentence against only what the paragraph cites. The paragraph is shown only if every sentence is supported |
| `limitation` | code | What obligations cannot show; for "why", that no cause is established when none is approved; and, for either request, that a possible factor named above is not shown by the figures |

**How to show it**
- Show each paragraph's `label`, then its `text`, exactly as sent. Mark `by: "model"` paragraphs visibly (for example "AI-written, checked against its sources"). Every amount, year, direction and `[C1]`/`[1]`/`[X1]` marker comes from code.
- `[C1]`, `[1]` markers open the report's citations as usual. `[X1]` markers point to `excerpts[]`: link the excerpt's `title` to its `url`. When `replayed` is true, add "recorded copy".
- If `cause_supported` is `false` on a why request, a code paragraph already says that no cause is established. When a model paragraph names a possible factor, on a why or an explain request, a code paragraph says that the figures do not show it is the cause. Do not add wording that suggests a cause.
- Show `note` in small text when it is not `null`.

### Example A: supported explanation (live report, two states)

Asked with the model on, replaying the recorded USAspending responses and EPA pages. **The model reply in this example is scripted** (it chose the fact `change`, excerpt `X2`, and wrote one interpretation citing `X2`, and the scripted check found its sentence supported), but it went through the real checks and rendering; `tests/test_explanations.py` checks this block against the code. Abridged to the `explanation`; the rest of the report has the fields of Example 1 above (Texas is `O1` here because it was named first), with `tool_calls: 3` (2 USAspending requests and 1 EPA page) and `model_calls: 3` (planning, writing, checking).

```json
{
  "request": "why",
  "status": "explained",
  "by": "model",
  "cause_supported": false,
  "paragraphs": [
    {
      "kind": "figures",
      "label": "What the figures show (written by code)",
      "by": "code",
      "text": "In FY2023, obligations to recipients in California were lower than to recipients in Texas by $164,144,078.00 [C1][C2].",
      "refs": [
        "change",
        "O1",
        "O2"
      ]
    },
    {
      "kind": "agency",
      "label": "What the agency's pages say (exact excerpts, quoted by code)",
      "by": "code",
      "text": "U.S. Environmental Protection Agency, \"Annual Allotment of Federal Funds to States, Tribes, and Territories\" (retrieved 2026-12-17): “For states and Puerto Rico, the annual allotment is established through a survey of water system capital improvement needs conducted every four years. The SDWA specifies percentages of the national grant funds for allotment to tribes and territories. The allotment to tribes and territories is made first with the remaining amount allotted to states. Each state receives a minimum annual allotment of one percent of the national grant funds after allotments for tribes, territories, and other national reserved programs are made.” [X2]",
      "refs": [
        "X2"
      ]
    },
    {
      "kind": "interpretation",
      "label": "Interpretation (model-written, checked against its sources; not a finding)",
      "by": "model",
      "text": "EPA sets each state's annual allotment through a survey of water system capital improvement needs.",
      "refs": [
        "X2"
      ]
    },
    {
      "kind": "limitation",
      "label": "Limits of this evidence",
      "by": "code",
      "text": "No agency passage approved for this comparison states why these obligations differ between these places, so this explanation does not give a cause. The excerpts are background only.",
      "refs": []
    },
    {
      "kind": "limitation",
      "label": "Limits of this evidence",
      "by": "code",
      "text": "Obligations are commitments to pay, recorded when a grant is awarded or amended. They are not payments (outlays), and they do not show what the money achieved.",
      "refs": []
    }
  ],
  "excerpts": [
    {
      "excerpt_id": "X1",
      "source_id": "epa-dwsrf-allotments",
      "agency": "U.S. Environmental Protection Agency",
      "title": "Annual Allotment of Federal Funds to States, Tribes, and Territories",
      "url": "https://www.epa.gov/dwsrf/annual-allotment-federal-funds-states-tribes-and-territories",
      "retrieved_at_utc": "2026-12-17T01:02:19Z",
      "response_sha256": "a60b2e50f028e39cfc23ac2d2281cc95f6181ee9f782caafebf76cb5f7ecf93f",
      "replayed": true,
      "text": "The Safe Drinking Water Act (SDWA) prescribes the process for the annual allotment of federal funds for the DWSRF program for states, tribes, and territories.",
      "states_reason": false
    },
    {
      "excerpt_id": "X2",
      "source_id": "epa-dwsrf-allotments",
      "agency": "U.S. Environmental Protection Agency",
      "title": "Annual Allotment of Federal Funds to States, Tribes, and Territories",
      "url": "https://www.epa.gov/dwsrf/annual-allotment-federal-funds-states-tribes-and-territories",
      "retrieved_at_utc": "2026-12-17T01:02:19Z",
      "response_sha256": "a60b2e50f028e39cfc23ac2d2281cc95f6181ee9f782caafebf76cb5f7ecf93f",
      "replayed": true,
      "text": "For states and Puerto Rico, the annual allotment is established through a survey of water system capital improvement needs conducted every four years. The SDWA specifies percentages of the national grant funds for allotment to tribes and territories. The allotment to tribes and territories is made first with the remaining amount allotted to states. Each state receives a minimum annual allotment of one percent of the national grant funds after allotments for tribes, territories, and other national reserved programs are made.",
      "states_reason": false
    }
  ],
  "source_requests": 1,
  "note": null
}
```

### Example B: insufficient evidence (extract report, the model's paragraph rejected)

"Why did nationwide DWSRF obligations rise from FY2022 to FY2023?", with a scripted model reply that chose excerpt `X1` and wrote an invented cause citing it (SYNTHETIC: "EPA confirms the change was caused by drought, not inflation."). Code's checks rejected the paragraph (so the sentence check was not called), and only code paragraphs are shown, and the agency paragraph is the excerpt itself. The `excerpts` array (six passages from two EPA pages, the same fields as in Example A) is omitted here. The `trace` step `explain` lists the rejected paragraph with problem codes only: `{"paragraph": 1, "problems": ["verification_claim", "cause_not_approved"]}`. `tests/test_explanations.py` checks this block against the code too.

```json
{
  "request": "why",
  "status": "fallback",
  "by": "code",
  "cause_supported": false,
  "paragraphs": [
    {
      "kind": "figures",
      "label": "What the figures show (written by code)",
      "by": "code",
      "text": "From FY2022 to FY2023, nationwide obligations rose by $2,594,540,665.00 (+82.6%) [1][2].",
      "refs": [
        "change",
        "1",
        "2"
      ]
    },
    {
      "kind": "agency",
      "label": "What the agency's pages say (exact excerpts, quoted by code)",
      "by": "code",
      "text": "U.S. Environmental Protection Agency, \"Water Infrastructure Investments\" (retrieved 2026-12-17): “The nation has underinvested in water infrastructure for too long. Insufficient water infrastructure threatens America’s security, and it risks people’s health, jobs, peace of mind, and future prosperity. The Infrastructure Investment and Jobs Act delivers more than $50 billion to EPA to improve our nation’s drinking water, wastewater, and stormwater infrastructure - the single largest investment in water that the federal government has ever made.” [X1]",
      "refs": [
        "X1"
      ]
    },
    {
      "kind": "limitation",
      "label": "Limits of this evidence",
      "by": "code",
      "text": "No agency passage approved for this comparison states why these obligations changed between these years, so this explanation does not give a cause. The excerpts are background only.",
      "refs": []
    },
    {
      "kind": "limitation",
      "label": "Limits of this evidence",
      "by": "code",
      "text": "Obligations are commitments to pay, recorded when a grant is awarded or amended. They are not payments (outlays), and they do not show what the money achieved.",
      "refs": []
    }
  ],
  "source_requests": 2,
  "note": "1 model selection(s) or paragraph(s) failed the checks and were not used."
}
```

A question whose premise is wrong ("Why were DWSRF obligations to recipients in California higher than Texas in FY2023?") gets a `correction` paragraph first, labelled "Check of the question (written by code)", that states the actual comparison. Only the new request's own words are checked, so "Why was Texas lower than California?" on a report that shows the opposite is corrected too. No model explanation is requested.

### Example C: an older report (or a lookup)

A report saved before this change, or any lookup, has no `explanation` key at all:

```json
{"report_kind": "live", "status": "answered", "answer": "Federal obligations for the ...", "comparison": {"type": "between_places", "direction": "lower"}, "chart": {"type": "bar"}}
```

Render it exactly as today. Do not show an empty explanation panel.

## Connecting Lovable to the laptop

The browser makes the calls, so a Lovable page open **on the demo laptop** can reach `http://localhost:8000`. The backend answers Chrome's local-network preflight (`Access-Control-Allow-Private-Network: true`) and allows any origin by default (`ALLOWED_ORIGINS=*` in `.env`; set it to the Lovable URLs if you prefer). Chrome may ask the first time to allow the site to access devices on the local network: click **Allow**.

**Adam to confirm:** that the Lovable preview and published URL can call `localhost:8000` in the browser used for the recording. This has not been tested from Lovable yet. If the browser blocks it, the fallback is to record with the backend test page, or to expose the laptop through a temporary tunnel. A tunnel needs a team decision because it makes the backend reachable from the internet.
