"""Record one real USAspending spending-over-time response as a test fixture.

    python scripts/record_usaspending.py --listing 66.458 --fy 2023 --stem sot_66458_fy2023_national
    python scripts/record_usaspending.py --listing 66.468 --fy 2023 --states CA --stem ...

The request goes through govtools (the same allowlist, timeout and size cap the app uses). The
raw response bytes are written unchanged to tests/fixtures/usaspending/<stem>.response.json,
the request body to <stem>.request.json, and the retrieval time to index.json. No key is used.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from govtools.http import Fetcher  # noqa: E402
from govtools.scope import KNOWN_PROGRAMS, Geography, Period, Program, Scope  # noqa: E402
from govtools.usaspending import get_obligations  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "usaspending"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listing", required=True, choices=sorted(KNOWN_PROGRAMS))
    ap.add_argument("--fy", type=int, required=True)
    ap.add_argument("--states", default="", help="comma-separated postal codes; empty means national")
    ap.add_argument("--basis", default="recipient_location", choices=["recipient_location", "place_of_performance"])
    ap.add_argument("--stem", required=True)
    a = ap.parse_args()

    states = [s for s in a.states.split(",") if s]
    scope = Scope(program=Program(assistance_listings=[a.listing], name=KNOWN_PROGRAMS[a.listing]),
                  period=Period(fiscal_year=a.fy),
                  geography=Geography(basis=a.basis if states else "national", states=states))
    ev = get_obligations(scope, Fetcher())

    (FIXTURES / f"{a.stem}.request.json").write_text(json.dumps(ev.request_body, separators=(",", ":")),
                                                      encoding="utf-8", newline="")
    (FIXTURES / f"{a.stem}.response.json").write_bytes(ev.response_bytes)
    index_path = FIXTURES / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index["recordings"] = [r for r in index["recordings"] if r["stem"] != a.stem] + [
        {"stem": a.stem, "endpoint": ev.endpoint, "retrieved_at_utc": ev.retrieved_at_utc}]
    index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8", newline="")
    rows = ev.response()["results"]
    print(f"{a.stem}: retrieved {ev.retrieved_at_utc}, sha256 {ev.sha256}")
    for r in rows:
        print(f"  FY{r['time_period']['fiscal_year']}: {r['aggregated_amount']}")


if __name__ == "__main__":
    main()
