"""Data rules: fiscal years, signed amounts, duplicates, and when a total may be called verified."""

from datetime import date
from decimal import Decimal

import pytest

from app import data
from tests.conftest import row

# Reference values: computed from the dated extract and independently matched to
# USAspending's spending_over_time API on 2026-12-15 (data/verification.json).
REFERENCE = {2022: (Decimal("3139360952.00"), 203, 6), 2023: (Decimal("5733901617.00"), 378, 2)}


@pytest.mark.parametrize("fy", [2022, 2023])
def test_reference_totals_from_dated_extract(fy):
    s = data.year_summary(data.load_dataset(), fy)
    total, rows, negative = REFERENCE[fy]
    assert (s["total"], s["row_count"], s["negative_rows"]) == (total, rows, negative)
    assert s["verified"] is True
    assert s["problems"] == []


def test_real_extract_reconciles_row_by_row():
    """Each total is exactly the sum of the rows a user can open, and every row is in one year."""
    ds = data.load_dataset()
    assert sum(len(data.year_rows(ds, fy)) for fy in ds.coverage_years) == len(ds.rows) == 581
    for fy in ds.coverage_years:
        public = [data.public_row(r) for r in data.year_summary(ds, fy)["rows"]]
        assert sum(Decimal(r["obligation"]) for r in public) == data.year_summary(ds, fy)["total"]


# Cases from the earlier build's T1 test (tests/unit/test_rules.py on branch 'build'), plus the edges.
@pytest.mark.parametrize("day,fy", [("2021-09-30", 2021), ("2021-10-01", 2022), ("2022-09-30", 2022),
                                    ("2022-10-01", 2023), ("2022-11-15", 2023), ("2023-01-01", 2023)])
def test_fiscal_year_boundaries(day, fy):
    assert data.fiscal_year(date.fromisoformat(day)) == fy


def test_rows_on_either_side_of_october_first_land_in_different_years(make_dataset):
    ds = make_dataset([row("K1", "2022-09-30", "100.00"), row("K2", "2022-10-01", "50.00")])
    assert data.year_summary(ds, 2022)["total"] == Decimal("100.00")
    assert data.year_summary(ds, 2023)["total"] == Decimal("50.00")


def test_negative_obligations_reduce_the_total(make_dataset):
    ds = make_dataset([row("K1", "2022-03-01", "1000.00"), row("K2", "2022-04-01", "-250.50")])
    s = data.year_summary(ds, 2022)
    assert s["total"] == Decimal("749.50")
    assert s["negative_rows"] == 1 and s["negative_total"] == Decimal("-250.50")


def test_exact_duplicate_is_counted_once_and_reported(make_dataset):
    r = row("K1", "2022-03-01", "1000.00")
    ds = make_dataset([r, dict(r), row("K2", "2022-03-02", "5.00")])
    s = data.year_summary(ds, 2022)
    assert s["total"] == Decimal("1005.00") and s["row_count"] == 2
    assert any("exact duplicate" in p for p in s["problems"])


def test_conflicting_duplicate_blocks_verification(make_dataset):
    ds = make_dataset([row("K1", "2022-03-01", "1000.00"), row("K1", "2022-03-01", "9000.00")])
    s = data.year_summary(ds, 2022)
    assert s["verified"] is False
    assert "conflicting duplicate" in s["verification_note"]
    assert any("different values" in p for p in s["problems"])


def test_source_fiscal_year_disagreement_is_reported(make_dataset):
    ds = make_dataset([row("K1", "2022-10-01", "10.00", fy=2022)])
    s = data.year_summary(ds, 2023)  # we count it by its action date
    assert s["total"] == Decimal("10.00")
    assert any("source says FY2022" in p for p in s["problems"])


def test_synthetic_data_is_never_marked_verified(make_dataset):
    """Even with the real verification file present, a different extract is not verified."""
    ds = make_dataset([row("K1", "2022-03-01", "3139360952.00")])
    s = data.year_summary(ds, 2022)
    assert s["verified"] is False
    assert "different file" in s["verification_note"]


def test_missing_check_says_what_is_missing(make_dataset):
    ds = make_dataset([row("K1", "2022-03-01", "1.00")], verification=None)
    s = data.year_summary(ds, 2022)
    assert s["verified"] is False
    assert "No independent check" in s["verification_note"]


def test_check_that_disagrees_is_explained(make_dataset, tmp_path):
    rows = [row("K1", "2022-03-01", "100.00")]
    ds = make_dataset(rows, verification=None)
    ver = {"extract_sha256": ds.extract_sha256, "checked_at_utc": "2026-12-15",
           "years": {"2022": {"usaspending_total": "999.00", "usaspending_rows": 1, "match": True}}}
    ds = make_dataset(rows, verification=ver)
    s = data.year_summary(ds, 2022)
    assert s["verified"] is False and "differs from the USAspending aggregate (999.00)" in s["verification_note"]


def _real_with_check(tmp_path, **changes):
    """The real extract with a doctored copy of its verification record (Astra review, P2)."""
    import json
    import shutil
    ver = json.loads(data.VERIFICATION.read_text(encoding="utf-8"))
    ver["years"]["2022"].update(changes)
    path = tmp_path / "verification.json"
    path.write_text(json.dumps(ver), encoding="utf-8")
    return data.load_dataset(verification_path=path)


def test_failed_recorded_check_is_not_verified(tmp_path):
    s = data.year_summary(_real_with_check(tmp_path, match=False), 2022)
    assert s["verified"] is False and "did not pass" in s["verification_note"]


def test_row_count_mismatch_is_not_verified_even_when_total_matches(tmp_path):
    s = data.year_summary(_real_with_check(tmp_path, usaspending_rows=204), 2022)
    assert s["total"] == REFERENCE[2022][0]  # same dollars...
    assert s["verified"] is False and "203 transactions but USAspending reported 204" in s["verification_note"]
