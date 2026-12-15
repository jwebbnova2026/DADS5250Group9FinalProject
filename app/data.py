"""Load the dated USAspending extract and compute every figure the app shows.

This is the only place totals are computed. The answer text, the chart and the
transaction table all call `year_summary`, so they cannot disagree.

Data rules (read these before changing anything):
- Fiscal year: the federal fiscal year N runs 1 Oct of N-1 to 30 Sep of N.
  We compute it from `action_date` ourselves and compare it with USAspending's
  `action_date_fiscal_year`; a row where the two differ is reported as a problem.
- Amounts: `federal_action_obligation` is signed. Negative rows are
  deobligations and are *included* (they reduce the total). Money is Decimal,
  never float.
- Duplicates: a transaction is identified by `assistance_transaction_unique_key`.
  An exact duplicate row is dropped (counted once) and reported. Two rows with the
  same key but different content are a conflict: that year's total is not
  reported as verified, because we cannot know which row is right.
- Verified: a year is "verified" only when data/verification.json was produced
  for this exact extract file (same SHA-256), its per-year check passed, and its
  independent USAspending total and row count both match ours exactly. Anything else is reported as unverified with
  the reason. Synthetic or edited files can therefore never show as verified.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
EXTRACT = DATA_DIR / "dwsrf_fy2022_fy2023_transactions.csv"
SOURCE = DATA_DIR / "source.json"
VERIFICATION = DATA_DIR / "verification.json"

KEY = "assistance_transaction_unique_key"
CENT = Decimal("0.01")


def fiscal_year(d: date) -> int:
    """Federal fiscal year: October-December belong to the next year's FY."""
    return d.year + 1 if d.month >= 10 else d.year


def award_url(award_key: str) -> str:
    # The bulk file's own `usaspending_permalink` column points at localhost:3000
    # (a USAspending bug), so we build the public award page URL ourselves.
    return f"https://www.usaspending.gov/award/{award_key}/"


@dataclass
class Dataset:
    rows: list[dict]  # clean, de-duplicated rows with parsed fields
    problems: list[dict] = field(default_factory=list)  # each has fiscal_year (or None) and message
    extract_sha256: str = ""
    source: dict = field(default_factory=dict)
    verification: dict | None = None
    coverage_years: tuple[int, ...] = ()


def load_dataset(
    csv_path: Path = EXTRACT,
    source_path: Path = SOURCE,
    verification_path: Path = VERIFICATION,
) -> Dataset:
    raw = csv_path.read_bytes()
    source = json.loads(source_path.read_text(encoding="utf-8")) if source_path.exists() else {}
    verification = (
        json.loads(verification_path.read_text(encoding="utf-8"))
        if verification_path.exists()
        else None
    )
    reader = csv.DictReader(raw.decode("utf-8").splitlines())
    rows, problems, seen = [], [], {}

    for line_no, r in enumerate(reader, start=2):  # line 1 is the header
        try:
            d = date.fromisoformat(r["action_date"])
            amount = Decimal(r["federal_action_obligation"])
        except (ValueError, InvalidOperation):
            problems.append({"fiscal_year": None, "message": f"line {line_no}: unreadable date or amount; row skipped"})
            continue
        fy = fiscal_year(d)
        key = r[KEY]
        if key in seen:
            first = seen[key]
            if first["_raw"] == r:
                problems.append({"fiscal_year": fy, "kind": "duplicate", "message": f"exact duplicate of transaction {key} dropped (line {line_no})"})
            else:
                first["_conflict"] = True
                problems.append({"fiscal_year": fy, "kind": "conflict", "message": f"transaction {key} appears twice with different values (line {line_no}); total for FY{fy} cannot be verified"})
            continue
        if r.get("action_date_fiscal_year") and r["action_date_fiscal_year"] != str(fy):
            problems.append({"fiscal_year": fy, "kind": "fy_mismatch", "message": f"transaction {key}: source says FY{r['action_date_fiscal_year']} but action date {d} is FY{fy}; counted in FY{fy}"})
        row = {
            "transaction_key": key,
            "award_key": r["assistance_award_unique_key"],
            "award_id": r["award_id_fain"],
            "modification": r["modification_number"],
            "action_date": d.isoformat(),
            "fiscal_year": fy,
            "obligation": amount,
            "action_type": r.get("action_type_description", ""),
            "recipient": r.get("recipient_name", ""),
            "state": r.get("recipient_state_code", ""),
            "description": r.get("transaction_description", ""),
            "award_url": award_url(r["assistance_award_unique_key"]),
            "_raw": r,
        }
        seen[key] = row
        rows.append(row)

    years = tuple(source.get("fiscal_years") or sorted({r["fiscal_year"] for r in rows}))
    return Dataset(
        rows=rows,
        problems=problems,
        extract_sha256=hashlib.sha256(raw).hexdigest(),
        source=source,
        verification=verification,
        coverage_years=years,
    )


@lru_cache(maxsize=1)
def default_dataset() -> Dataset:
    return load_dataset()


def year_rows(ds: Dataset, fy: int) -> list[dict]:
    return [r for r in ds.rows if r["fiscal_year"] == fy]


def verification_status(ds: Dataset, fy: int, total: Decimal, row_count: int, conflicts: bool) -> tuple[bool, str]:
    """Return (verified, explanation). See module docstring for the rule."""
    if conflicts:
        return False, f"FY{fy} has conflicting duplicate transactions in the extract."
    v = ds.verification
    if not v:
        return False, "No independent check has been recorded for this extract (run scripts/verify_totals.py)."
    if v.get("extract_sha256") != ds.extract_sha256:
        return False, "The independent check was recorded for a different file than the one loaded."
    check = (v.get("years") or {}).get(str(fy))
    if not check:
        return False, f"The independent check did not cover FY{fy}."
    if check.get("match") is not True:
        return False, f"The recorded independent check for FY{fy} did not pass ({v.get('checked_at_utc')})."
    usa = Decimal(check["usaspending_total"])
    if usa != total:
        return False, f"Our FY{fy} total differs from the USAspending aggregate ({usa}) checked on {v.get('checked_at_utc')}."
    # A missing or extra zero-dollar row leaves the total unchanged, so the count is checked too.
    if check.get("usaspending_rows") != row_count:
        return False, (f"FY{fy} has {row_count} transactions but USAspending reported "
                       f"{check.get('usaspending_rows')} on {v.get('checked_at_utc')}.")
    return True, (
        f"Matches the USAspending spending_over_time total (to the cent) and transaction count for FY{fy}, "
        f"checked {v.get('checked_at_utc')}."
    )


def year_summary(ds: Dataset, fy: int) -> dict:
    """The one function behind the answer, the chart bar and the citation table."""
    rows = year_rows(ds, fy)
    total = sum((r["obligation"] for r in rows), Decimal("0")).quantize(CENT)
    conflicts = any(r.get("_conflict") for r in rows)
    verified, note = verification_status(ds, fy, total, len(rows), conflicts)
    return {
        "fiscal_year": fy,
        "total": total,
        "row_count": len(rows),
        "negative_rows": sum(1 for r in rows if r["obligation"] < 0),
        "negative_total": sum((r["obligation"] for r in rows if r["obligation"] < 0), Decimal("0")).quantize(CENT),
        "verified": verified,
        "verification_note": note,
        "problems": [p["message"] for p in ds.problems if p.get("fiscal_year") == fy],
        "rows": rows,
    }


def public_row(r: dict) -> dict:
    """Row as sent to the browser: amount as an exact string, no internal fields."""
    out = {k: v for k, v in r.items() if not k.startswith("_")}
    out["obligation"] = str(r["obligation"].quantize(CENT))
    return out


def money(x: Decimal) -> str:
    """$3,139,360,952.00 style; negative as -$1,234.00."""
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.2f}"
