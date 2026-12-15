"""Independently check the app's yearly totals against USAspending.

Run (needs internet):  python scripts/verify_totals.py

For each fiscal year it compares three numbers that are produced separately:
  1. the app's total      - app.data.year_summary (the code the UI uses)
  2. a plain re-sum       - this script reads the CSV itself with the csv module
  3. USAspending's total  - the spending_over_time API, grouped by fiscal year,
                            with the same program and date filters
and also compares row counts with USAspending's transaction-count API.

It writes data/verification.json, tied to the extract's SHA-256. The app shows a
year as "verified" only if this file exists for the loaded extract and (1) == (3).
Exit code is 1 if anything disagrees, so the result is never silently accepted.

Note: USAspending revises old records. If you re-run this months later, a small
difference can mean the source changed after our extract date, not a bug.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import data  # noqa: E402

API = "https://api.usaspending.gov/api/v2"


def post_json(url: str, body: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


def main() -> None:
    source = json.loads(data.SOURCE.read_text(encoding="utf-8"))
    program = source["assistance_listing"]
    raw = data.EXTRACT.read_bytes()

    # (2) plain re-sum, deliberately not using app.data
    plain: dict[str, Decimal] = {}
    plain_rows: dict[str, int] = {}
    for r in csv.DictReader(raw.decode("utf-8").splitlines()):
        fy = r["action_date_fiscal_year"]
        plain[fy] = plain.get(fy, Decimal("0")) + Decimal(r["federal_action_obligation"])
        plain_rows[fy] = plain_rows.get(fy, 0) + 1

    ds = data.load_dataset(verification_path=Path("does-not-exist"))
    ok = True
    years = {}
    for fy in source["fiscal_years"]:
        start, end = f"{fy - 1}-10-01", f"{fy}-09-30"
        filters = {"program_numbers": [program], "time_period": [{"start_date": start, "end_date": end}]}
        over_time = post_json(f"{API}/search/spending_over_time/", {"group": "fiscal_year", "filters": filters})
        match = [x for x in over_time["results"] if x["time_period"]["fiscal_year"] == str(fy)]
        usa_total = Decimal(str(match[0]["aggregated_amount"])).quantize(data.CENT) if match else Decimal("0.00")
        counts = post_json(f"{API}/search/spending_by_transaction_count/", {"filters": filters})["results"]
        usa_rows = sum(counts.values())

        app_sum = data.year_summary(ds, fy)
        app_total, app_rows = app_sum["total"], app_sum["row_count"]
        plain_total = plain.get(str(fy), Decimal("0")).quantize(data.CENT)
        year_ok = app_total == plain_total == usa_total and app_rows == plain_rows.get(str(fy)) == usa_rows
        ok &= year_ok
        years[str(fy)] = {
            "app_total": str(app_total),
            "plain_resum_total": str(plain_total),
            "usaspending_total": str(usa_total),
            "app_rows": app_rows,
            "plain_rows": plain_rows.get(str(fy), 0),
            "usaspending_rows": usa_rows,
            "usaspending_rows_by_type": counts,
            "match": year_ok,
        }
        print(
            f"FY{fy}: app {data.money(app_total)} | re-sum {data.money(plain_total)} | "
            f"USAspending {data.money(usa_total)} | rows {app_rows}/{plain_rows.get(str(fy))}/{usa_rows} "
            f"-> {'MATCH' if year_ok else 'MISMATCH'}"
        )

    result = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "extract_file": data.EXTRACT.name,
        "extract_sha256": hashlib.sha256(raw).hexdigest(),
        "method": (
            "Compared app.data totals, an independent csv re-sum, and USAspending "
            "/search/spending_over_time/ (group=fiscal_year) plus /search/spending_by_transaction_count/, "
            "same Assistance Listing and fiscal-year date range."
        ),
        "endpoints": [f"{API}/search/spending_over_time/", f"{API}/search/spending_by_transaction_count/"],
        "all_match": ok,
        "years": years,
    }
    data.VERIFICATION.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {data.VERIFICATION.relative_to(ROOT)} (all_match={ok})")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
