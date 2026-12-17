"""The shared scope schema and the USAspending request rules (expansion plan sections 4 and 7).

One scope describes one figure: program, measure, one period and a geography. The same schema
is used in the interpreted question, in every tool request and in every saved observation, so
they can be compared field by field. Moved here from app/live.py in build step 3 so that the
tools (and, in step 4, the MCP server) do not depend on the web app.

Rules:
- A program's name comes from its Assistance Listing (KNOWN_PROGRAMS), never from the question or
  the model. A name that does not belong to its listing is refused.
- spending_over_time_request builds the only request body accepted for a scope. A scope it cannot
  represent (another program, quarters, months, agency or other filters) raises NotRepresentable:
  the question is declined, never broadened.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SPENDING_OVER_TIME = "https://api.usaspending.gov/api/v2/search/spending_over_time/"

# Assistance Listings the tools can request. Names shown to users come from here.
KNOWN_PROGRAMS = {"66.468": "Drinking Water State Revolving Fund (DWSRF)",
                  "66.458": "Clean Water State Revolving Fund (CWSRF)"}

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
# Every model refuses unknown fields: a county, a recipient or a calendar year that the request
# cannot express must fail validation, never be dropped while the statewide figure is fetched.

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Program(_Strict):
    assistance_listings: list[str] = Field(min_length=1)
    name: str


class Period(_Strict):
    fiscal_year: int = Field(ge=2008, le=2100)  # USAspending search starts at 2007-10-01 (FY2008)
    quarter: int | None = Field(default=None, ge=1, le=4)
    month: int | None = Field(default=None, ge=1, le=12)


class Geography(_Strict):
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


class Scope(_Strict):
    """One figure's full scope. The same fields are used in the plan, the request and the observation."""
    program: Program
    agency: dict | None = None
    measure: Literal["obligations"] = "obligations"
    period: Period
    geography: Geography
    other_filters: list[str] = []


class RequestPlan(_Strict):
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
