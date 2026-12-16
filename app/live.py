"""Live reports: figures fetched from the USAspending API for one question.

Implements build step 1 of docs/expansion_plan.md: the report contract (sections 3-6).
The tools that fetch evidence (govtools, the MCP server) arrive in step 3. Until then the
evidence comes from recorded responses, and this module turns it into a report.

Rules (read these before changing anything):
- Request plan: before anything is fetched, the question becomes an operation (values,
  compare_places, compare_years, combined) and a list of required scopes, one per figure.
  Every scope has exactly one period.
- Programs: a program's name comes from its resolved Assistance Listing (KNOWN_PROGRAMS), never
  from the question or the model. A name that does not belong to its listing is refused.
- Evidence must match its scope exactly: its saved request body must equal the request this
  module builds for that scope, and its endpoint, method, fiscal-year grouping, transaction
  level and period must be what that request asks for. Same dollars with other metadata are
  never accepted. Each required scope needs exactly one piece of evidence. A
  duplicate or a missing one makes the report "unsupported", with no figures.
- A missing result (no row for the fiscal year) is not a zero. It blocks the answer.
- Code writes every sentence. Amounts are Decimal, parsed from the raw response with
  parse_float=Decimal, never float.
- Cross-check: a live figure for DWSRF (66.468), by recipient location, for a fiscal year
  the verified extract covers, is compared with the extract's recipient-state rows. A
  mismatch withholds the figure, and the whole report becomes "unsupported" (no chart, no
  comparison, no figure in any text). The check stays in the report for inspection.
- "Verified" is reserved for extract reports. Live figures are "matched", "not_checked",
  "incomplete" or "mismatch".
- Citation IDs are assigned here, once per report (C1, C2, ... in the order of the required
  scopes), so two inputs with the same ID cannot collide.
- Labels: every sentence names its own program, place and year. A chart is drawn only when its
  bar labels are unambiguous (only the year varies, or only the place varies).
- Comparisons: between places "higher"/"lower"/"equal"; over time "rose"/"fell"/"unchanged".
  A percentage is given only for a change over time whose starting amount is above zero.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import data

SPENDING_OVER_TIME = "https://api.usaspending.gov/api/v2/search/spending_over_time/"

# Assistance Listings this step can name. Build step 3 adds names resolved by find_programs.
KNOWN_PROGRAMS = {"66.468": "Drinking Water State Revolving Fund (DWSRF)"}

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "the District of Columbia", "PR": "Puerto Rico", "GU": "Guam",
    "VI": "the U.S. Virgin Islands", "AS": "American Samoa", "MP": "the Northern Mariana Islands",
}


# ---------------------------------------------------------------- scope and request plan

class Program(BaseModel):
    assistance_listings: list[str] = Field(min_length=1)
    name: str


class Period(BaseModel):
    fiscal_year: int = Field(ge=2008, le=2100)  # USAspending search starts at 2007-10-01 (FY2008)
    quarter: int | None = Field(default=None, ge=1, le=4)
    month: int | None = Field(default=None, ge=1, le=12)


class Geography(BaseModel):
    basis: Literal["recipient_location", "place_of_performance", "national"]
    states: list[str] = []

    @field_validator("states")
    @classmethod
    def known_distinct_codes(cls, v: list[str]) -> list[str]:
        """Postal codes are upper-cased, must be known, and may not repeat ("ca" is CA; CA, CA is refused)."""
        codes = [c.strip().upper() for c in v]
        unknown = [c for c in codes if c not in STATE_NAMES]
        if unknown:
            raise ValueError(f"unknown state code(s): {', '.join(unknown)}")
        if len(set(codes)) != len(codes):
            raise ValueError("a state code is repeated")
        return codes

    @model_validator(mode="after")
    def states_match_basis(self) -> "Geography":
        if (self.basis == "national") == bool(self.states):
            raise ValueError("a national scope names no states; a state scope names at least one")
        return self


class Scope(BaseModel):
    """One figure's full scope. The same fields are used in the plan, the request and the observation."""
    program: Program
    agency: dict | None = None
    measure: Literal["obligations"] = "obligations"
    period: Period
    geography: Geography
    other_filters: list[str] = []


class RequestPlan(BaseModel):
    operation: Literal["values", "compare_places", "compare_years", "combined"]
    required_scopes: list[Scope] = Field(min_length=1)


class NotRepresentable(ValueError):
    """The first build cannot fetch this scope; the question is declined, never broadened."""


def spending_over_time_request(scope: Scope) -> dict:
    """The exact request body for one scope. Evidence is accepted only if its body equals this."""
    listings = scope.program.assistance_listings
    if len(listings) != 1 or listings[0] not in KNOWN_PROGRAMS:
        raise NotRepresentable(f"Assistance Listing {', '.join(listings)} is not a program this version can name")
    if scope.program.name != KNOWN_PROGRAMS[listings[0]]:
        raise NotRepresentable(f"'{scope.program.name}' is not the name of Assistance Listing {listings[0]}")
    if scope.period.quarter is not None or scope.period.month is not None:
        raise NotRepresentable("quarters and months are not available in this version")
    if scope.agency or scope.other_filters:
        raise NotRepresentable("agency and other filters are not available in this version")
    fy = scope.period.fiscal_year
    filters: dict = {"program_numbers": list(scope.program.assistance_listings),
                     "time_period": [{"start_date": f"{fy - 1}-10-01", "end_date": f"{fy}-09-30"}]}
    locations = [{"country": "USA", "state": s} for s in scope.geography.states]
    if scope.geography.basis == "national":
        if locations:
            raise NotRepresentable("a national scope cannot name states")
    elif not locations:
        raise NotRepresentable("a state scope must name at least one state")
    elif scope.geography.basis == "recipient_location":
        filters["recipient_locations"] = locations
    else:
        filters["place_of_performance_locations"] = locations
    return {"group": "fiscal_year", "filters": filters}


def plan_problem(plan: RequestPlan) -> str | None:
    """Why the operation does not fit its scopes, or None."""
    s = plan.required_scopes
    if any(a == b for i, a in enumerate(s) for b in s[i + 1:]):
        return "the same figure is requested twice"

    def same(a: Scope, b: Scope, except_field: str) -> bool:
        da, db = a.model_dump(), b.model_dump()
        da.pop(except_field), db.pop(except_field)
        return da == db

    if plan.operation == "compare_places":
        if len(s) != 2 or not same(s[0], s[1], "geography") or s[0].geography.basis != s[1].geography.basis \
                or len(s[0].geography.states) != 1 or len(s[1].geography.states) != 1 \
                or s[0].geography.states == s[1].geography.states:
            return "a comparison between places needs two single-state figures that differ only in state"
    elif plan.operation == "compare_years":
        if len(s) != 2 or not same(s[0], s[1], "period") or s[0].period == s[1].period:
            return "a change over time needs two figures that differ only in period"
    elif plan.operation == "combined":
        if len(s) != 1 or len(s[0].geography.states) < 2:
            return "a combined total needs one figure covering two or more states"
    return None


# ---------------------------------------------------------------- evidence

@dataclass
class Evidence:
    """One saved API request and its raw response bytes."""
    citation_id: str
    endpoint: str
    method: str
    request_body: dict
    retrieved_at_utc: str
    response_bytes: bytes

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


def fiscal_year_rows(response: dict, fy: int) -> list[dict]:
    return [r for r in response.get("results", []) if str(r.get("time_period", {}).get("fiscal_year")) == str(fy)]


def amount_from(ev: Evidence, scope: Scope) -> Decimal | None:
    """The scope's amount, or None when USAspending returned no row for its fiscal year."""
    rows = fiscal_year_rows(ev.response(), scope.period.fiscal_year)
    if len(rows) != 1 or rows[0].get("aggregated_amount") is None:
        return None
    return Decimal(rows[0]["aggregated_amount"]).quantize(data.CENT)


# ---------------------------------------------------------------- labels and checks

def place_phrase(g: Geography) -> str:
    if g.basis == "national":
        return "nationwide"
    names = [STATE_NAMES.get(s, s) for s in g.states]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    combined = " combined" if len(names) > 1 else ""
    if g.basis == "recipient_location":
        return f"to recipients in {joined}{combined}"
    return f"for work performed in {joined}{combined}"


def program_label(p: Program) -> str:
    return f"{p.name}, Assistance Listing {', '.join(p.assistance_listings)}"


def scope_label(s: Scope) -> str:
    where = {"recipient_location": "recipients located in", "place_of_performance": "performed in"}.get(s.geography.basis)
    place = "nationwide" if not where else f"{where} {' and '.join(STATE_NAMES.get(x, x) for x in s.geography.states)}"
    short = s.program.name.split("(")[-1].rstrip(")") if "(" in s.program.name else s.program.name
    return f"{short} ({', '.join(s.program.assistance_listings)}) obligations, {place}, FY{s.period.fiscal_year}"


def extract_check(scope: Scope, amount: Decimal, ds: data.Dataset) -> dict:
    """Compare a live figure with the verified extract, when the extract covers exactly that scope."""
    fy = scope.period.fiscal_year
    covered = (scope.program.assistance_listings == [ds.source.get("assistance_listing")]
               and scope.geography.basis == "recipient_location" and fy in ds.coverage_years
               and not (scope.period.quarter or scope.period.month or scope.agency or scope.other_filters))
    if not covered:
        return {"status": "not_checked", "compared_with": None,
                "note": "No second source covers exactly this scope."}
    if not data.year_summary(ds, fy)["verified"]:
        return {"status": "not_checked", "compared_with": None,
                "note": "The loaded extract is not the independently verified file, so it is not used as a check."}
    rows = [r for r in data.year_rows(ds, fy) if r["state"] in scope.geography.states]
    ours = sum((r["obligation"] for r in rows), Decimal("0")).quantize(data.CENT)
    states = ", ".join(scope.geography.states)
    compared_with = (f"dated DWSRF extract (retrieved {str(ds.source.get('retrieved_at_utc', ''))[:10]}, "
                     f"SHA-256 {ds.extract_sha256[:8]}…), recipient state {states}, FY{fy}")
    if ours == amount:
        names = " and ".join(STATE_NAMES.get(s, s) for s in scope.geography.states)
        return {"status": "matched", "compared_with": compared_with,
                "note": f"Matches the dated extract's {len(rows)} {names} transactions to the cent."}
    return {"status": "mismatch", "compared_with": compared_with, "live_total": str(amount),
            "compared_total": str(ours), "compared_rows": len(rows),
            "note": "The live figure differs from the dated extract for the same scope, so it is withheld."}


# ---------------------------------------------------------------- the report

def _unsupported(base: dict, reason: str, observations: list | None = None, citations: list | None = None) -> dict:
    return {**base, "status": "unsupported", "answer": None, "unsupported_reason": reason,
            "observations": observations or [], "comparison": None, "chart": None, "citations": citations or []}


def build_live_report(question: str, plan: RequestPlan, evidence: list[tuple[Scope, Evidence]], ds: data.Dataset,
                      mode: str = "model", mode_note: str = "", trace: list | None = None,
                      model_calls: int = 0, max_tool_calls: int = 6) -> tuple[dict, list[Evidence]]:
    """Build a live report from a plan and its evidence. Returns (report, evidence to save)."""
    base = {"report_kind": "live", "question": question, "combined_question": question, "follows_up": None,
            "clarification_question": None, "mode": mode, "mode_note": mode_note,
            "request_plan": plan.model_dump(), "trace": list(trace or []), "model_calls": model_calls,
            "tool_calls": len(evidence), "max_tool_calls": max_tool_calls}

    problem = plan_problem(plan)
    if problem:
        return _unsupported(base, f"This question cannot be answered as asked: {problem}."), []
    try:
        expected = [spending_over_time_request(s) for s in plan.required_scopes]
    except NotRepresentable as e:
        return _unsupported(base, f"This version cannot answer that: {e}."), []

    # Each required scope needs exactly one piece of evidence whose request matches it.
    matches: list[list[Evidence]] = [[] for _ in plan.required_scopes]
    for scope, ev in evidence:
        hits = [i for i, s in enumerate(plan.required_scopes) if s == scope and ev.request_body == expected[i]]
        if not hits:
            return _unsupported(base, f"Evidence {ev.citation_id} does not match any figure the question needs."), []
        matches[hits[0]].append(ev)
    for s, m in zip(plan.required_scopes, matches):
        if len(m) != 1:
            what = "no result" if not m else f"{len(m)} results"
            return _unsupported(base, f"There was {what} for {scope_label(s)}, so no figures are shown."), []
        problem = evidence_problem(m[0])
        if problem:
            return _unsupported(base, f"The result for {scope_label(s)} was refused: {problem}."), []

    used = [replace(m[0], citation_id=f"C{n}") for n, m in enumerate(matches, start=1)]
    observations, withheld = [], []
    for n, (s, ev) in enumerate(zip(plan.required_scopes, used), start=1):
        amount = amount_from(ev, s)
        if amount is None:
            return _unsupported(base, f"USAspending returned no result for {scope_label(s)}, so no figures are shown."), []
        check = extract_check(s, amount, ds)
        if check["status"] == "mismatch":
            withheld.append(s)
        shown = None if check["status"] == "mismatch" else amount
        observations.append({
            "observation_id": f"O{n}", "scope": s.model_dump(), "scope_label": scope_label(s),
            "amount": None if shown is None else str(shown),
            "amount_display": None if shown is None else data.money(shown),
            "source_label": f"USAspending.gov API, spending over time, retrieved {ev.retrieved_at_utc[:10]}",
            "citation_id": ev.citation_id, "check": check, "_amount": amount,
        })

    citations = [{
        "citation_id": ev.citation_id,
        "text": (f"USAspending.gov API, POST /api/v2/search/spending_over_time/, Assistance Listing "
                 f"{', '.join(s.program.assistance_listings)}, {_location_text(s.geography)}, action dates "
                 f"{s.period.fiscal_year - 1}-10-01 to {s.period.fiscal_year}-09-30, transaction level, "
                 f"retrieved {ev.retrieved_at_utc[:16].replace('T', ' ')} UTC."),
        "detail_path": f"/api/reports/{{report_id}}/citations/{ev.citation_id}",
    } for s, ev in zip(plan.required_scopes, used)]

    if withheld:
        reason = ("The live USAspending figure for " + "; ".join(scope_label(s) for s in withheld)
                  + " did not match the dated extract for the same scope, so no figures are shown. "
                  "Open the citation to inspect the failed check.")
        for o in observations:
            o.pop("_amount")
        return _unsupported(base, reason, observations, citations), used

    comparison = _comparison(plan, observations)
    answer = _answer(plan, observations, comparison)
    chart = _chart(plan, observations)
    for o in observations:
        o.pop("_amount")
    report = {**base, "status": "answered", "answer": answer, "unsupported_reason": None,
              "observations": observations, "comparison": comparison, "chart": chart, "citations": citations}
    return report, used


def _location_text(g: Geography) -> str:
    if g.basis == "national":
        return "nationwide"
    word = "recipients located in" if g.basis == "recipient_location" else "place of performance in"
    return f"{word} {' and '.join(g.states)}"


def _comparison(plan: RequestPlan, obs: list[dict]) -> dict | None:
    if plan.operation not in ("compare_places", "compare_years"):
        return None
    a, b = obs[0]["_amount"], obs[1]["_amount"]
    diff = b - a
    if plan.operation == "compare_places":
        direction = "higher" if diff > 0 else "lower" if diff < 0 else "equal"
        return {"type": "between_places", "from": obs[0]["observation_id"], "to": obs[1]["observation_id"],
                "direction": direction, "difference": str(abs(diff)), "difference_display": data.money(abs(diff))}
    direction = "rose" if diff > 0 else "fell" if diff < 0 else "unchanged"
    pct = (diff / a * 100).quantize(Decimal("0.1")) if a > 0 else None  # no percentage from zero or below
    return {"type": "over_time", "from": obs[0]["observation_id"], "to": obs[1]["observation_id"],
            "direction": direction, "difference": str(abs(diff)), "difference_display": data.money(abs(diff)),
            "percent_change": None if pct is None else str(pct)}


def _answer(plan: RequestPlan, obs: list[dict], comparison: dict | None) -> str:
    scopes = [Scope.model_validate(o["scope"]) for o in obs]
    first = scopes[0]

    def full(s: Scope, o: dict) -> str:
        return (f"Federal obligations for the {program_label(s.program)}, {place_phrase(s.geography)} "
                f"were {o['amount_display']} in FY{s.period.fiscal_year} [{o['citation_id']}].")

    if plan.operation in ("values", "combined"):  # each figure carries its own full scope
        return " ".join(full(s, o) for s, o in zip(scopes, obs))
    parts = [full(first, obs[0])]
    for s, o in zip(scopes[1:], obs[1:]):  # comparisons: plan_problem guarantees one varying dimension
        lead = "They" if s.geography == first.geography else place_phrase(s.geography)
        lead = lead[0].upper() + lead[1:]
        verb = "were" if lead == "They" else "they were"
        parts.append(f"{lead} {verb} {o['amount_display']} in FY{s.period.fiscal_year} [{o['citation_id']}].")
    if comparison and comparison["type"] == "between_places":
        fy = first.period.fiscal_year
        pa, pb = place_phrase(scopes[0].geography), place_phrase(scopes[1].geography)
        if comparison["direction"] == "equal":
            parts.append(f"In FY{fy}, obligations {pb} were equal to obligations {pa}.")
        else:
            parts.append(f"In FY{fy}, obligations {pb} were {comparison['direction']} than {pa} by "
                         f"{comparison['difference_display']}.")
    elif comparison:
        fa, fb = scopes[0].period.fiscal_year, scopes[1].period.fiscal_year
        if comparison["direction"] == "unchanged":
            parts.append(f"From FY{fa} to FY{fb}, obligations were unchanged.")
        else:
            pct = f" ({comparison['percent_change']}%)" if comparison["percent_change"] is not None else ""
            parts.append(f"From FY{fa} to FY{fb}, obligations {comparison['direction']} by "
                         f"{comparison['difference_display']}{pct}.")
    return " ".join(parts)


def _varying(scopes: list[Scope]) -> set[str]:
    dumps = [s.model_dump() for s in scopes]
    return {k for k in dumps[0] if any(d[k] != dumps[0][k] for d in dumps[1:])}


def _chart(plan: RequestPlan, obs: list[dict]) -> dict | None:
    """Bars labelled by year or by place. None when the labels would not tell the bars apart."""
    scopes = [Scope.model_validate(o["scope"]) for o in obs]
    varying = _varying(scopes)
    basis = {"recipient_location": "Recipient state", "place_of_performance": "Place of performance"}
    if varying == {"period"}:
        x = f"Fiscal year ({place_phrase(scopes[0].geography)})"
        labels = [f"FY{s.period.fiscal_year}" for s in scopes]
    elif varying <= {"geography"} and len({s.geography.basis for s in scopes}) == 1:
        x = f"{basis.get(scopes[0].geography.basis, 'Nationwide')} (FY{scopes[0].period.fiscal_year})"
        labels = [" and ".join(STATE_NAMES.get(st, st) for st in s.geography.states) or "Nationwide" for s in scopes]
    else:
        return None
    return {"type": "bar", "x_label": x, "y_label": "Obligations (USD)",
            "bars": [{"label": label, "observation_id": o["observation_id"], "value": float(o["_amount"]),
                      "amount": o["amount"], "check_status": o["check"]["status"]}
                     for label, o in zip(labels, obs)]}


# ---------------------------------------------------------------- citation detail

def citation_detail(report: dict, evidence: dict) -> dict:
    """What GET /api/reports/{id}/citations/{cid} returns: the saved request, its result and check."""
    response = json.loads(evidence["response_bytes"].decode("utf-8"), parse_float=Decimal, parse_int=Decimal)
    obs = [o for o in report.get("observations", []) if o["citation_id"] == evidence["citation_id"]]
    years = {o["scope"]["period"]["fiscal_year"] for o in obs}
    rows = []
    for fy in sorted(years):
        for r in fiscal_year_rows(response, fy):
            rows.append({"time_period": r.get("time_period"),
                         **{k: (None if r.get(k) is None else str(Decimal(r[k]).quantize(data.CENT)))
                            for k in ("aggregated_amount", "Grant_Obligations")}})
    return {
        "report_id": report["report_id"], "citation_id": evidence["citation_id"],
        "observation_ids": [o["observation_id"] for o in obs],
        "endpoint": evidence["endpoint"], "method": evidence["method"], "request_body": evidence["request_body"],
        "retrieved_at_utc": evidence["retrieved_at_utc"], "response_sha256": evidence["response_sha256"],
        "spending_level": response.get("spending_level"), "result_rows_used": rows,
        "observations": [{"observation_id": o["observation_id"], "scope_label": o["scope_label"],
                          "amount": o["amount"], "amount_display": o["amount_display"]} for o in obs],
        "check": obs[0]["check"] if len(obs) == 1 else [o["check"] for o in obs],
        "reproduce": ("POST request_body to endpoint. USAspending revises past records, so a new request "
                      "may return a different amount."),
        "response_messages": response.get("messages", []),
    }
