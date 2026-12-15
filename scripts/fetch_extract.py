"""Download the dated USAspending extract the app answers from.

Run once (needs internet):  python scripts/fetch_extract.py

What it does
1. Asks USAspending's bulk-download API for every prime transaction under one
   Assistance Listing (CFDA) number, with action dates in the two fiscal years.
2. Waits for the zip file, keeps the assistance prime-transaction CSV, and
   writes a trimmed copy to data/ with only the columns the app uses.
3. Writes data/source.json: the exact request, download URL, retrieval time
   and SHA-256 hashes, so anyone can tell which extract a total came from.

Data rules decided here (so nobody has to guess):
- Rows are kept exactly as USAspending returned them: original transaction
  keys, signed obligation amounts (negative = deobligation), original dates.
- The only edits are (a) dropping unused columns and (b) shortening the free-text
  transaction description to 200 characters for display.
- Rows are sorted by action date, then transaction key, so the file diffs cleanly.
- The raw zip goes to data/raw/ (gitignored); it can be re-downloaded.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
API = "https://api.usaspending.gov/api/v2"

PROGRAM_NUMBER = "66.468"  # Capitalization Grants for Drinking Water State Revolving Funds
START, END = "2021-10-01", "2023-09-30"  # FY2022 + FY2023
OUT_CSV = DATA / "dwsrf_fy2022_fy2023_transactions.csv"

KEEP = [
    "assistance_transaction_unique_key",
    "assistance_award_unique_key",
    "award_id_fain",
    "modification_number",
    "action_date",
    "action_date_fiscal_year",
    "federal_action_obligation",
    "action_type_description",
    "recipient_name",
    "recipient_state_code",
    "awarding_agency_name",
    "cfda_number",
    "cfda_title",
    "last_modified_date",
    "transaction_description",
]


def post_json(url: str, body: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.load(resp)


def main() -> None:
    request_body = {
        "filters": {
            "program_numbers": [PROGRAM_NUMBER],
            "time_period": [{"start_date": START, "end_date": END}],
        },
        "file_format": "csv",
        "limit": 500000,
    }
    print("Requesting download job ...")
    job = post_json(f"{API}/download/transactions/", request_body)
    status_url, file_url = job["status_url"], job["file_url"]

    for _ in range(60):  # up to ~10 minutes
        status = get_json(status_url)
        print("  status:", status["status"])
        if status["status"] == "finished":
            break
        if status["status"] == "failed":
            sys.exit(f"USAspending reported a failed download: {status.get('message')}")
        time.sleep(10)
    else:
        sys.exit("Timed out waiting for USAspending download.")

    with urllib.request.urlopen(file_url, timeout=300) as resp:
        raw_zip = resp.read()
    retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (DATA / "raw").mkdir(parents=True, exist_ok=True)
    (DATA / "raw" / Path(file_url).name).write_bytes(raw_zip)

    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = [n for n in zf.namelist() if n.startswith("Assistance_PrimeTransactions")]
        if len(names) != 1:
            sys.exit(f"Expected one assistance prime-transaction file, found {names}")
        raw_csv = zf.read(names[0])

    rows = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8"))))
    missing = [c for c in KEEP if c not in rows[0]]
    if missing:
        sys.exit(f"USAspending file is missing expected columns: {missing}")

    trimmed = []
    for r in rows:
        t = {c: r[c] for c in KEEP}
        t["transaction_description"] = " ".join(t["transaction_description"].split())[:200]
        trimmed.append(t)
    trimmed.sort(key=lambda t: (t["action_date"], t["assistance_transaction_unique_key"]))

    with OUT_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=KEEP)
        w.writeheader()
        w.writerows(trimmed)

    source = {
        "publisher": "USAspending.gov (U.S. Department of the Treasury)",
        "program": "Capitalization Grants for Drinking Water State Revolving Funds",
        "program_short": "Drinking Water State Revolving Fund (DWSRF)",
        "assistance_listing": PROGRAM_NUMBER,
        "awarding_agency": "Environmental Protection Agency",
        "coverage_start": START,
        "coverage_end": END,
        "fiscal_years": [2022, 2023],
        "measure": "federal_action_obligation (signed; negative values are deobligations)",
        "api_endpoint": f"{API}/download/transactions/",
        "api_request": request_body,
        "download_file_url": file_url,
        "source_file_in_zip": names[0],
        "retrieved_at_utc": retrieved_at,
        "raw_zip_sha256": hashlib.sha256(raw_zip).hexdigest(),
        "raw_csv_sha256": hashlib.sha256(raw_csv).hexdigest(),
        "raw_row_count": len(rows),
        "extract_file": OUT_CSV.name,
        "extract_sha256": hashlib.sha256(OUT_CSV.read_bytes()).hexdigest(),
        "extract_row_count": len(trimmed),
        "edits": [
            "kept only the columns listed in scripts/fetch_extract.py KEEP",
            "transaction_description whitespace-collapsed and cut to 200 characters",
            "rows sorted by action_date then assistance_transaction_unique_key",
        ],
    }
    (DATA / "source.json").write_text(json.dumps(source, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(trimmed)} rows to {OUT_CSV.relative_to(ROOT)} and data/source.json")
    print("Next: python scripts/verify_totals.py")


if __name__ == "__main__":
    main()
