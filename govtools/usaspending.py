"""USAspending tools (expansion plan section 7, build step 3).

get_obligations(scope) fetches one scope's obligations from the spending-over-time search and
returns the saved request and the raw response as Evidence. Amounts stay in the Evidence, which
the app keeps and saves with the report; the model never sees them.

Rules:
- The request body is built only by scope.spending_over_time_request, so a request always carries
  the scope's full program, period and location filters.
- A response is accepted only if it is the fiscal-year, transaction-level result its request asks
  for (evidence_problem). Amounts are parsed as Decimal, never float.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal

from .http import Fetcher, ToolError
from .scope import SPENDING_OVER_TIME, NotRepresentable, Scope, spending_over_time_request


@dataclass
class Evidence:
    """One saved API request and its raw response bytes."""
    citation_id: str
    endpoint: str
    method: str
    request_body: dict
    retrieved_at_utc: str
    response_bytes: bytes
    replayed: bool = False  # True: the bytes came from a recording (GOVTOOLS_REPLAY, tests), not a new request

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.response_bytes).hexdigest()

    def response(self) -> dict:
        return json.loads(self.response_bytes.decode("utf-8"), parse_float=Decimal, parse_int=Decimal)


def evidence_problem(ev: Evidence) -> str | None:
    """Why this saved response is not the fiscal-year, transaction-level result its request asks for."""
    if ev.endpoint != SPENDING_OVER_TIME or ev.method != "POST":
        return f"{ev.method} {ev.endpoint} is not the spending-over-time search"
    try:
        r = ev.response()
    except (ValueError, UnicodeDecodeError):
        return "the saved response is not readable JSON"
    if not isinstance(r, dict):
        return "the saved response is not a JSON object"
    if r.get("group") != "fiscal_year":
        return f"the response is grouped by {r.get('group')!r}, not by fiscal year"
    if r.get("spending_level") != "transactions":
        return f"the response is at the {r.get('spending_level')!r} level, not the transaction level"
    results = r.get("results")
    if not isinstance(results, list) or not all(isinstance(x, dict) for x in results):
        return "the response has no list of results"
    if any(not isinstance(x.get("time_period"), dict) or set(x["time_period"]) != {"fiscal_year"} for x in results):
        return "the response has periods other than whole fiscal years"
    for x in results:
        amount = x.get("aggregated_amount")
        # JSON numbers are parsed as Decimal; true, strings and NaN are not amounts.
        if amount is not None and not (isinstance(amount, Decimal) and amount.is_finite()):
            return f"the amount {amount!r} is not a number"
    return None


def get_obligations(scope: Scope, fetcher: Fetcher, citation_id: str = "C?") -> Evidence:
    """Fetch one scope's obligations. Raises NotRepresentable or ToolError, never returns a guess."""
    body = spending_over_time_request(scope)  # raises NotRepresentable
    raw, retrieved = fetcher.post(SPENDING_OVER_TIME, body)
    ev = Evidence(citation_id, SPENDING_OVER_TIME, "POST", body, retrieved, raw,
                  replayed=getattr(fetcher.transport, "replayed", False))
    problem = evidence_problem(ev)
    if problem:
        raise ToolError(f"the USAspending response was refused: {problem}")
    return ev


__all__ = ["Evidence", "evidence_problem", "get_obligations", "NotRepresentable", "ToolError"]
