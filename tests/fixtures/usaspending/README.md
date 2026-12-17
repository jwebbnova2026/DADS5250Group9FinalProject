# Recorded USAspending responses

Raw response bytes from `POST https://api.usaspending.gov/api/v2/search/spending_over_time/`, recorded 2026-12-16 03:28 UTC (California and Texas at 03:28:05Z, combined at 03:28:08Z). No key or account was used. The request body for each response is in the matching `.request.json` file. Do not edit the response files: their SHA-256 hashes are quoted in `docs/API_FOR_LOVABLE.md`.

| File stem | Recipient location | FY2023 `aggregated_amount` |
|---|---|---|
| `sot_66468_fy2023_ca` | CA | 313116922.0 |
| `sot_66468_fy2023_tx` | TX | 477261000.0 |
| `sot_66468_fy2023_ca_tx_combined` | CA and TX in one filter | 790377922.0 |

Added by `scripts/record_usaspending.py` (2026-12-16 04:49:36 UTC), the second program:

| File stem | Program | Recipient location | FY2023 `aggregated_amount` |
|---|---|---|---|
| `sot_66458_fy2023_national` | Clean Water SRF (66.458) | nationwide | 2619834180.0 |

Added by `scripts/record_context.py` (2026-12-17 01:02:19 UTC), the curated EPA context pages that explanations quote (`govtools/sources.json`). These are plain `GET` requests, so there is no `.request.json` file; `index.json` marks them `"method": "GET"`. The HTML is saved byte for byte, so it keeps the pages' own trailing whitespace; `.gitattributes` excludes these files from whitespace checks.

| File stem | Page |
|---|---|
| `ctx_epa-water-infrastructure-investments` | https://www.epa.gov/infrastructure/water-infrastructure-investments |
| `ctx_epa-dwsrf-allotments` | https://www.epa.gov/dwsrf/annual-allotment-federal-funds-states-tribes-and-territories |
| `ctx_epa-cwsrf-about` | https://www.epa.gov/cwsrf/about-cwsrf |

Both kinds share one budget at question time: at most `MAX_TOOL_CALLS_PER_RUN` (default 6) government requests per question, of which at most 2 are context pages (`docs/expansion_plan.md` section 9).

`index.json` lists every recording with its endpoint and retrieval time. `govtools.http.RecordedTransport` replays a response only when the request body (or, for a context page, the URL) matches a recording exactly; any other request is refused. Add recordings only with the two scripts.
