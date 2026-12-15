# API handoff for the Lovable frontend

Owner of the frontend: Adam. Owner of the backend: John. The backend runs on the demo laptop at `http://localhost:8000` (start command in the README). Interactive docs: `http://localhost:8000/docs`. The backend test page at `http://localhost:8000/` is a working reference for every call below.

**Rules for the frontend**
- Never put keys in Lovable. The OpenAI key and the invite code live only in the backend `.env`. The user types the invite code; the frontend just forwards it.
- Show figures exactly as the API returns them. Use `total_display` for text and `value` only to size chart bars. Do not round, add or re-compute.
- Send `Authorization: Bearer <token>` on every call after sign-in. Bearer tokens, not cookies.
- Errors come back as `{"detail": "..."}` with 401 (not signed in), 403 (bad invite code), 404 (not found, including another account's report), 409 (an old report's source extract has since changed) or 422 (empty question). Show `detail` to the user.

## Screens and the calls they need

| Screen | Call | Notes |
|---|---|---|
| Sign in | `POST /api/login` `{"username","password"}` → `{"token","username","invited"}` | Demo accounts: `researcher_a` / `demo-pass-a`, `researcher_b` / `demo-pass-b` (fictitious, set in `.env`). |
| Header / account | `GET /api/me` → `{"username","invited","model_configured","model_runs_left_today","max_model_calls_per_run"}` | Show "Model runs left today" if you like. |
| Invite | `POST /api/invite` `{"code"}` → `{"invited": true}` | Unlocks paid model runs for that account. |
| Topic card | `GET /api/topic` → `{"name","reference_question","source":{...}}` (no sign-in needed) | Show the program name, coverage and retrieval date. Pre-fill the question box with `reference_question`. |
| Ask | `POST /api/ask` `{"question", "follow_up_to"?: report_id, "use_model"?: true}` → report | See "Report" below. May take 5–20 s in model mode, so show a spinner. |
| History | `GET /api/reports` → `{"reports":[{"report_id","created_at","question","status"}]}` | Only the signed-in account's reports. |
| Open old report | `GET /api/reports/{report_id}` → report, plus `source_current` | If `source_current` is false, the data file changed after this report was made: show a notice and offer "Ask again". Its year details return 409. |
| Verify a year | `GET /api/reports/{report_id}/years/{fiscal_year}` → year detail | Call when the user clicks a bar or a citation. Path is given in `citations[].detail_path`. |
| Sign out | `POST /api/logout` | |

## Report (`POST /api/ask` response)

Branch on `status`:
- `"answered"`: show `answer` (it contains `[1]`, `[2]` markers that match `citations[].id`), the chart from `chart.bars`, and the citations list. Clicking bar *or* citation calls `detail_path`.
- `"needs_clarification"`: show `clarification_question` and a reply box. Send the reply as a new `POST /api/ask` with `follow_up_to` set to this `report_id`.
- `"unsupported"`: show `unsupported_reason`. There is no chart.

Also show `mode_note` in small text: whether the model or the free offline interpreter answered, and why. `trace` is a "How this answer was produced" panel for the demo: interpretation JSON, plan check, and tool calls. `evidence_by` is `"model"` when the model's own tool calls retrieved every year, otherwise `"code"`. If `tool_fallback` is true, show a small "tool fallback" tag. Render it collapsed, as formatted JSON.

Each bar has `verified`. Mark verified bars with ✓ and say "verified against USAspending"; for an unverified bar, show `years[].verification_note`.

## Year detail (`GET .../years/{fy}`)

Show: `reported_total_display`, `rows_sum_display`, a green "reconciles" badge if `reconciles` is true (red otherwise), `verification_note`, `negative_rows`, any `problems`, and a table of `rows` with columns `action_date`, `transaction_key` (link to `award_url`), `recipient`, `state`, `modification`, `obligation` (string with sign, so negative values are deobligations; colour them red). FY2022 has 203 rows and FY2023 has 378, so a scrollable table or pagination in the UI is fine.

## One working example (recorded from the running backend, 2026-12-15; answer and note wording updated after the review fixes)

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

## Connecting Lovable to the laptop

The browser makes the calls, so a Lovable page open **on the demo laptop** can reach `http://localhost:8000`. The backend answers Chrome's local-network preflight (`Access-Control-Allow-Private-Network: true`) and allows any origin by default (`ALLOWED_ORIGINS=*` in `.env`; set it to the Lovable URLs if you prefer). Chrome may ask the first time to allow the site to access devices on the local network: click **Allow**.

**Adam to confirm:** that the Lovable preview and published URL can call `localhost:8000` in the browser used for the recording. This has not been tested from Lovable yet. If the browser blocks it, the fallback is to record with the backend test page, or to expose the laptop through a temporary tunnel. A tunnel needs a team decision because it makes the backend reachable from the internet.
