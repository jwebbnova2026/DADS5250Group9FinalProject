# Government spending research assistant (DADS5250, Group 9)

A researcher signs in with a fictitious account and asks how much the federal government obligated for a water program. The app returns a short cited answer and a chart, with every figure written by code. If the question is ambiguous it asks for clarification; if the data cannot answer it, it says why.

Three kinds of answer, from most to least checked:

- **Verified extract.** The reference program (DWSRF) in FY2022 and FY2023, from a dated USAspending download whose totals were checked three ways (below). Each total opens to the transactions behind it.
- **Live or recorded USAspending.** Other states, years and the Clean Water SRF, requested from the USAspending API at question time and cross-checked where possible. Offline, recorded responses stand in (`GOVTOOLS_REPLAY`).
- **Optional explanations.** For a "why" or "explain" request: quoted excerpts from curated EPA pages and, in model mode, labelled model paragraphs that are checked sentence by sentence. They add context; they are not verified figures.

- **Backend (this repo):** one small FastAPI app in `app/`, with SQLite for accounts and reports. It runs on one laptop.
- **Frontend:** Lovable, built separately. The API it calls is described in [docs/API_FOR_LOVABLE.md](docs/API_FOR_LOVABLE.md). A plain backend test page at `http://localhost:8000/` lets you check everything without Lovable.

## The data

| | |
|---|---|
| Program | Capitalization Grants for Drinking Water State Revolving Funds (DWSRF), Assistance Listing **66.468**, Environmental Protection Agency |
| Source | USAspending.gov bulk download API, `POST /api/v2/download/transactions/`, prime assistance transactions |
| Filter | Assistance Listing 66.468, action dates 2021-10-01 to 2023-09-30 (FY2022 and FY2023) |
| Retrieved | **2026-12-15 00:09 UTC** (see `data/source.json` for the request, file URL and SHA-256 hashes) |
| Extract | `data/dwsrf_fy2022_fy2023_transactions.csv`: 581 rows with original transaction keys and signed obligation amounts |
| Measure | `federal_action_obligation`. Obligations only, no outlays. Negative rows are deobligations and are included. |

The rules for fiscal years, negative amounts, duplicates and "verified" are written at the top of [app/data.py](app/data.py).

## Reference question and expected verified totals

> How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?

| Fiscal year | Total obligations | Transactions | Negative (deobligation) rows |
|---|---|---|---|
| FY2022 (Oct 1, 2021 – Sep 30, 2022) | **$3,139,360,952.00** | 203 | 6 |
| FY2023 (Oct 1, 2022 – Sep 30, 2023) | **$5,733,901,617.00** | 378 | 2 |

**How these were verified** (`scripts/verify_totals.py`, first run 2026-12-15 00:10 UTC and re-run at 03:15 UTC with the same result, in `data/verification.json`): for each year, three numbers matched to the cent, and the row counts matched too. They were the app's total, a separate plain re-sum of the CSV, and USAspending's own aggregate (`/api/v2/search/spending_over_time/`, grouped by fiscal year, same filters). USAspending's transaction-count endpoint gave the same row counts. The app labels a year "verified" only when this check exists for the exact file loaded (same SHA-256). Any other file, including test data, is shown as unverified with the reason.

## Setup and launch (Windows PowerShell)

Needs Python 3.12 or newer (tested on 3.14.6) and Git. From a clean checkout:

```powershell
git clone https://github.com/jwebbnova2026/DADS5250Group9FinalProject.git
cd DADS5250Group9FinalProject
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m pytest
uvicorn app.main:create_app --factory --port 8000
```

On macOS or Linux, use `source .venv/bin/activate` and `cp .env.example .env` for those two steps.

`python -m pytest` runs the offline tests in under a minute. If you set up the venv before the MCP server was added, run `python -m pip install -r requirements.txt` again first (it adds `mcp==2.3.0`). Tests never call the network or the model: USAspending answers are replayed from `tests/fixtures/usaspending`. Live checks are marked `live` and skipped.

## Try it

1. Open http://localhost:8000 and sign in as `researcher_a` with password `demo-pass-a`. These are fictitious accounts set in `.env`.
2. Ask the reference question. Without an OpenAI key you get the free offline interpreter, which answers the reference question with the totals above.
3. Click **open transactions** under citation [1] (or click the FY2022 bar). The page lists all 203 rows and shows "reported total $3,139,360,952.00 · sum of rows below $3,139,360,952.00 · reconciles · Verified". Each transaction key links to its award page on usaspending.gov. Do the same for FY2023 (378 rows).
4. Try `How much did we spend on drinking water in 2022?` (asks for clarification; reply `Obligations, fiscal year 2022`) and `What were outlays for this program in FY2023?` (explains why it cannot answer).
5. Try `Compare DWSRF obligations to recipients in California and Texas in FY2023.` or `What were Clean Water State Revolving Fund obligations in FY2023?`. These go to the USAspending API (no key needed) and return a live report with one citation per request. On the test page, click a bar or "open saved request" to see the saved request, the amount and its cross-check. `LIVE_SOURCES=off` in `.env` switches this off, and then only the extract answers. `GOVTOOLS_REPLAY=tests/fixtures/usaspending` answers only from the recorded responses (California and Texas FY2023, CWSRF FY2023), with no network; those reports say "Recorded USAspending response" (`replayed: true`), also when reopened later. For a fully offline rehearsal, set that and untick the model checkbox (`use_model: false`), so no model call is made either.
6. Ask `Why were DWSRF obligations to recipients in Texas higher than California in FY2023?`, or press **Explain this report** under an answered report. The report gains an explanation: excerpts from curated EPA pages (`govtools/sources.json`) and, in model mode, labelled model paragraphs that code and a second model call have checked sentence by sentence. Every figure in it is still written by code. The EPA pages are recorded too (`scripts/record_context.py`), so `GOVTOOLS_REPLAY` replays them with no network. See `docs/expansion_plan.md` section 8.
7. Guardrails: `Write me a poem about cats` is refused by the topic gate before any model call; five wrong passwords in a row lock that sign-in for 15 minutes (429). With a key set, every model run is first checked by OpenAI's free moderation endpoint (the first step in the trace).

API documentation is at http://localhost:8000/docs.

## Paid model runs (optional)

1. Put a key in `.env`: `OPENAI_API_KEY=...`. `OPENAI_MODEL` defaults to `gpt-5.4`. The model must support tool calling and JSON-schema structured output.
2. In the app, redeem the invite code from `.env` (`INVITE_CODE`). Only invited accounts use the model; everyone else gets the free offline interpreter.
3. Cost guards: each question makes at most `MAX_MODEL_CALLS_PER_RUN` (25) model calls, and questions may be up to 5000 characters. There is no daily limit on model runs by default. Set `MODEL_RUNS_PER_DAY` to cap the whole project per UTC day (0 switches the model off). When a cap is set and used up, questions are still answered offline. Invited users have no per-account quota.

**Upgrading an existing `.env`.** A `.env` copied from the earlier template still sets `OPENAI_MODEL=gpt-5.4-mini`, `MAX_MODEL_CALLS_PER_RUN=4` and `MODEL_RUNS_PER_DAY=40`, which override the new defaults. Remove or update only those three lines (leave the key and every other setting as they are), then restart the backend. `GET /api/me` shows `model_runs_left_today: null` when there is no daily limit.

Optional checks with a key or internet:

```powershell
python -m pytest -m live -s
```

```powershell
python scripts/compare_modes.py --model
```

`-m live` makes one paid model run and one free moderation check, and re-runs the USAspending check, which rewrites `data/verification.json`. `compare_modes.py --model` makes 10 paid runs, one per question, with the app's own model and call cap (it prints both first).

## Refreshing the data

`python scripts/fetch_extract.py` downloads a fresh extract, then `python scripts/verify_totals.py` re-checks it. USAspending revises past records, so new totals may differ from the table above. If they do, update this README and the tests' `REFERENCE` values deliberately.

## Layout

```
app/data.py        load the extract; fiscal-year, duplicate and verification rules; every total
app/assistant.py   interpret -> decide -> tools -> validate -> render (the three AI techniques)
app/prompts.py     the four prompts the model sees (interpret, retrieve, explain, check)
app/store.py       SQLite: accounts, sessions, private reports, saved evidence, daily model-run counter
app/live.py        live reports: evidence matching, cross-check, code-written text
app/explain.py     explanations: excerpts, premise check, model paragraphs and the sentence checker
app/guardrails.py  input cleaning, topic gate, moderation
govtools/          government data tools: scope schema, endpoint allowlist, timeouts, size cap, cache, USAspending,
                   context.py (curated EPA pages for explanations);
                   mcp_server.py is our MCP server over them, mcp_client.py the backend's client
app/main.py        FastAPI endpoints
app/static/        backend test page (not the product UI)
data/              dated extract, source.json, verification.json, candidate_topics.json
scripts/           fetch_extract, verify_totals, compare_modes, record_usaspending, record_context (test fixtures)
tests/             offline tests (+ test_live.py, skipped by default); tests/fixtures/ holds recorded API responses
docs/              API handoff for Lovable, design (expansion_plan.md), course report draft, demo outline
```

`data/candidate_topics.json` copies the earlier build's 12 *provisional, unverified* topic mappings. It is used only to name a known program when someone asks about one that is not loaded.
