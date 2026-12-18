"""Turn a researcher's question into a cited, verified answer.

Pipeline for one question (a "run"):
  1. interpret  - model mode: one structured-output call (INTERPRET_PROMPT + JSON schema).
                  offline mode: a keyword interpreter that fills the same fields.
  2. decide     - model mode first checks the plan against the question: anything the question
                  names that the plan left out is added, and anything the plan contradicts
                  or invents is replaced by the question's own reading (check_plan). Then
                  plain Python rules turn the interpretation into answer / clarify /
                  unsupported, and write the clarifying question or refusal from templates.
                  Python, not the model, has the final say on coverage and on every word.
  3. retrieve   - model mode: the model calls tools to retrieve the evidence (no figures).
                  offline mode: Python calls the same tool function directly.
                  The model must retrieve every requested year itself; if it does not, code
                  retrieves them and the report is labelled as a tool fallback.
  4. write      - code writes every factual sentence from a fixed template. The model
                  writes no answer prose (see the note above PLACEHOLDER).
  5. render     - placeholders become figures from data.year_summary, the same numbers
                  that feed the chart and the transaction table.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol

from datetime import date

from pydantic import BaseModel, ConfigDict, ValidationError

from govtools.http import ToolError
from govtools.tools import Tools

from . import data, live
from .prompts import INTERPRET_PROMPT, RETRIEVE_PROMPT

TOPIC_NAME = "Drinking Water State Revolving Fund (DWSRF)"
DWSRF_TERMS = ["drinking water", "dwsrf", "this program", "the program"]
CANDIDATES = Path(__file__).resolve().parents[1] / "data" / "candidate_topics.json"


# ---------------------------------------------------------------- programs
#
# Explicit Assistance Listing numbers and the two SRF abbreviations are resolved here, before
# the model's choice is accepted (Astra step 2 review, finding 2). Program names shown to the
# user come from this catalog, never from the model.

def _candidate_topics() -> list[dict]:
    if not CANDIDATES.exists():
        return []
    return json.loads(CANDIDATES.read_text(encoding="utf-8"))["topics"]


def program_catalog() -> dict[str, str]:
    """Assistance Listing -> program name. Clean Water SRF is listed because it is the program most
    easily confused with ours; the rest come from the earlier build's provisional taxonomy."""
    catalog = {"66.468": "Drinking Water State Revolving Fund", "66.458": "Clean Water State Revolving Fund"}
    for topic in _candidate_topics():
        for listing in topic["assistance_listings"]:
            catalog.setdefault(listing, topic["name"])
    return catalog


CATALOG = program_catalog()
# A listing may end a sentence ("66.458.") but may not have extra numeric parts ("66.458.1", "166.458").
LISTING = r"(?<![\d.])(\d{2}\.\d{3})(?!\d|\.\d)"
PROGRAM_NAMES = {r"drinking water state revolving funds?": "66.468", r"drinking water srfs?": "66.468",
                 r"dwsrfs?": "66.468", r"clean water state revolving funds?": "66.458",
                 r"clean water srfs?": "66.458", r"cwsrfs?": "66.458"}
AMBIGUOUS_SRF = r"\b(revolving (loan )?funds?|srfs?)\b"


def resolve_programs(text: str) -> dict:
    """Listings the text names explicitly (numbers, full SRF names, DWSRF/CWSRF), and the candidates
    when it names a revolving fund without saying which one."""
    t = text.lower()
    named = re.findall(LISTING, t)
    for pattern, listing in PROGRAM_NAMES.items():
        if re.search(rf"\b{pattern}\b", t):
            named.append(listing)
    named = list(dict.fromkeys(named))
    ambiguous = []
    if not named and re.search(AMBIGUOUS_SRF, t) and not re.search(r"drinking water|clean water", t):
        ambiguous = ["66.468", "66.458"]
    return {"listings": named, "ambiguous": ambiguous}


# Programs the live tools can request (build step 3). Each has its own topic code.
LIVE_TOPICS = {"dwsrf": "66.468", "cwsrf": "66.458"}


def find_other_topic(text: str) -> str | None:
    """Why the text's program cannot be answered: a program the tools cannot request, or more than
    one program in one question. None when it names at most one requestable program."""
    named = resolve_programs(text)["listings"]
    others = [x for x in named if x not in LIVE_TOPICS.values()]
    if others:
        return "; ".join(f"The {CATALOG[x]} ({x})" if x in CATALOG else f"Assistance Listing {x}" for x in others)
    if len(named) > 1:
        return "A question about more than one program (" + " and ".join(f"{CATALOG[x]}, {x}" for x in named) + ")"
    t = text.lower()
    for topic in _candidate_topics():
        for alias in [topic["name"], *topic["aliases"]]:
            if re.search(r"\b" + re.escape(alias.lower()) + r"\b", t):
                return f"{topic['name']} (candidate topic {topic['topic_id']}, not loaded)"
    return None


def program_topic(text: str) -> tuple[str, list[str]]:
    """(topic, candidate listings) as the question states it: the reading the model may not override."""
    progs = resolve_programs(text)
    if find_other_topic(text):
        return "other", []
    if progs["listings"] == ["66.458"]:
        return "cwsrf", []
    if progs["listings"] == ["66.468"] or any(term in text.lower() for term in DWSRF_TERMS):
        return "dwsrf", []
    if progs["ambiguous"]:
        return "none", progs["ambiguous"]
    return "none", []


# ---------------------------------------------------------------- places and periods

# State and territory names -> postal codes, from the display names in live.STATE_NAMES.
STATE_CODES = {name.lower().removeprefix("the "): code for code, name in live.STATE_NAMES.items()}
STATE_CODES.update({"virgin islands": "VI", "washington dc": "DC", "washington, d.c.": "DC"})
POSTAL = set(live.STATE_NAMES)
# Postal codes that are also common words. After "in/for/to/from/of" they count as a place only
# when what follows looks like the rest of a place phrase ("in me in FY2023", "in ca and me");
# then the question is clarified, never answered nationally.
AMBIGUOUS_CODES = {"in", "or", "me", "oh", "ok", "hi", "as", "id", "la", "de", "co", "al", "pa", "ma", "mo", "ne", "va"}
PLACE_SEP = r"\s*(?:,|and\b|&|vs\b\.?|versus\b)\s*"
PLACE_LIST = re.compile(r"\b(?:in|for|to|from|of|within|vs\.?|versus|than)\s+([a-z]{2}(?:" + PLACE_SEP + r"[a-z]{2})*)\b")
PLACE_END = re.compile(r"\s*($|[?.!,;:]|and\b|&|\d|fy|fiscal|(?:in|for|during)\s+(?:fy|fiscal|\d|'|the\b))")


def find_places(question: str) -> tuple[list[str], list[str]]:
    """(postal codes named, ambiguous two-letter places). Case-insensitive for place phrases."""
    t = re.sub(r"state revolving funds?", " ", question.lower())  # the program name contains "state"
    found, ambiguous = [], []
    for name, code in sorted(STATE_CODES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(name)}\b", t):
            # A placeholder word, so "in California in FY2023" does not leave "in in" behind,
            # and "west virginia" is not also read as "virginia".
            t = re.sub(rf"\b{re.escape(name)}\b", " placename ", t)
            found.append(code)
    # A postal code that is not also a common word is a place wherever it stands ("CA DWSRF ...",
    # "... FY2023, ca"), so it can never be read past (Astra step 3 re-review, finding 1).
    found += [c.upper() for c in re.findall(r"\b([a-z]{2})\b", t) if c.upper() in POSTAL and c not in AMBIGUOUS_CODES]
    if not question.isupper():  # in an all-caps question, IN/OR/ME are ordinary words
        found += sorted(set(re.findall(r"\b([A-Z]{2})\b", question)) & (POSTAL - {"IN", "OR", "ME", "OK", "HI", "AS", "ID"}))
    for m in PLACE_LIST.finditer(t):
        items = re.split(PLACE_SEP, m.group(1))
        is_list = len(items) > 1 and all(x.upper() in POSTAL for x in items)
        for n, code in enumerate(items if is_list else items[:1]):
            if code.upper() not in POSTAL:
                continue
            if code not in AMBIGUOUS_CODES:
                found.append(code.upper())
            elif is_list or PLACE_END.match(t, m.start(1) + len(code)):
                ambiguous.append(code)
    found = list(dict.fromkeys(found))
    low = question.lower()

    def first_mention(code: str) -> int:
        names = [n for n, c in STATE_CODES.items() if c == code] + [code.lower()]
        hits = [m.start() for n in names for m in re.finditer(rf"\b{re.escape(n)}\b", low)]
        return min(hits) if hits else len(low)

    found.sort(key=first_mention)  # in the order the question names them (CA vs TX: CA first)
    # "in me ... Maine": a two-letter word whose state is also named in full is resolved, not ambiguous.
    ambiguous = [a for a in dict.fromkeys(ambiguous) if a.upper() not in found]
    return found, ambiguous


def find_states(question: str) -> list[str]:
    return find_places(question)[0]


PERFORMED = r"perform|place of performance|where the work|work (?:done |carried out )?in|projects? (?:located )?in"
TO_RECIPIENTS = r"recipients? (?:located |based )?in|to recipients|grantees? in|awarded to"


def find_basis(question: str) -> str:
    """Which location the question means. Both at once ("recipients in CA doing work in TX") is "mixed",
    which no single scope can carry yet, so it is declined."""
    t = question.lower()
    performed, recipients = bool(re.search(PERFORMED, t)), bool(re.search(TO_RECIPIENTS, t))
    if performed and recipients:
        return "mixed"
    return "place_of_performance" if performed else "recipient_location" if recipients else "unspecified"


MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
MONTH_ABBR = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
              "oct": 10, "nov": 11, "dec": 12}
QUARTER_WORDS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}


def find_periods(question: str) -> tuple[list[int], list[int]]:
    """Fiscal quarters (Q1, "first quarter") and months named in the question."""
    t = question.lower()
    quarters = {int(q) for q in re.findall(r"\bq\s?([1-4])\b", t)}
    quarters |= {QUARTER_WORDS[w] for w in re.findall(r"\b(first|1st|second|2nd|third|3rd|fourth|4th) quarter\b", t)}
    months = set()
    for n, name in enumerate(MONTHS, start=1):
        if name == "may":  # "may" is usually the verb
            if re.search(r"\b(in|of|during) may\b|\bmay (of )?(fy ?)?'?\d{2,4}\b", t):
                months.add(n)
        elif re.search(rf"\b{name}\b", t):
            months.add(n)
    for abbr, n in MONTH_ABBR.items():  # "Jan. of FY2023", "oct 2022", "in sept"
        if re.search(rf"\b{abbr}\b\.?(?=\s*(?:of\b|in\b|,|'|\d|fy))|\b(?:in|during|of)\s+{abbr}\b", t):
            months.add(n)
    return sorted(quarters), sorted(months)


def extract_years(t: str) -> list[int]:
    """All years in the text: 2022, FY2022, FY22, fiscal '22, and ranges such as FY2019 to FY2021."""
    years = {int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", t)}
    years |= {2000 + int(y) for y in re.findall(r"\bfy\s?'?(\d{2})(?!\d)", t)}
    years |= {2000 + int(y) for y in re.findall(r"'(\d{2})(?!\d)", t)}
    for a, b in re.findall(r"((?:19|20)\d{2})\s*(?:to|through|thru|-|–)\s*(?:fy\s?)?((?:19|20)\d{2})", t):
        lo, hi = sorted((int(a), int(b)))
        if hi - lo <= 30:
            years |= set(range(lo, hi + 1))
    return sorted(years)


COMBINE_WORDS = r"\b(combined|together|in total|altogether|sum of|added up)\b"
COMPARE_WORDS = r"\b(compare|compared|comparison|versus|vs\.?|than|higher|lower|difference|change|changed|rise|rose|fall|fell|grow|grew|increase|increased|decrease|decreased)\b"


def explicit_operation(t: str) -> str | None:
    """"combined" or "compare" when the question says so, else None."""
    if re.search(COMBINE_WORDS, t):
        return "combined"
    if re.search(COMPARE_WORDS, t):
        return "compare"
    return None


def find_operation(t: str, states: list[str], years: list[int]) -> str:
    """The operation the question's shape supports. Two places in one year, or two years for one place,
    are shown with their comparison whether or not the question says "compare": the figures fetched
    are the same either way. Only a combined total, which fetches different data, needs the words."""
    op = explicit_operation(t)
    if op == "combined" and len(states) >= 2:
        return "combined"
    if len(states) == 2 and (op == "compare" or len(set(years)) == 1):
        return "compare_places"
    if len(set(years)) == 2 and len(states) <= 1:
        return "compare_years"
    return "values"


# ---------------------------------------------------------------- filters (closed codes)
#
# The model reports other restrictions only as these codes, and the refusal text comes from here
# (Astra step 2 review, finding 3). "To recipients in California" is a location, not a breakdown.

FILTERS = {
    "by_state": (r"\b(by state|per state|each state|which states?|state[- ]by[- ]state|all states)\b", "breakdown: by state"),
    "by_recipient": (r"\b(by recipient|per recipient|each recipient|which recipients?|top recipients?|list (?:of )?recipients)\b",
                     "breakdown: by recipient"),
    "county": (r"\b(county|counties)\b", "breakdown: county"),
    "city": (r"\b(city|cities)\b", "breakdown: city"),
    "tribe": (r"\b(tribes?|tribal)\b", "breakdown: tribe"),
    "congressional_district": (r"\bcongressional district", "breakdown: congressional district"),
    "zip_code": (r"\bzip ?codes?\b", "breakdown: zip code"),
    "by_month": (r"\b(by month|per month|monthly|each month)\b", "breakdown: by month"),
    "by_quarter": (r"\b(quarterly|by quarter|per quarter|each quarter)\b", "breakdown: by quarter"),
    "by_award": (r"\b(by|per|each|for each) (award|grant|project|transaction)s?\b", "breakdown: by award"),
    "average": (r"\baverage|\bmean\b|\bmedian\b|\bper (award|grant|recipient|transaction|project|capita|person|resident)\b",
                "calculation: average or per-unit figure"),
    "ranking": (r"\b(largest|biggest|smallest|highest|lowest|top \w+|rank\w*|most|least)\b", "calculation: ranking"),
    "count": (r"\bhow many\b|\bnumber of\b|\bcount of\b", "calculation: count"),
    "share": (r"\bshare of\b|\bproportion\b|\bratio\b|\bper ?cent of\b", "calculation: share or ratio"),
    "other": (None, "a recipient, part of a year, grouping or other wording that this version cannot apply"),
}


def find_restrictions(question: str) -> list[str]:
    """Filter codes for the breakdowns and calculations the question names, plus "other" when a
    qualifier phrase is left that nothing here recognises (Astra step 2 re-review, finding 1)."""
    t = re.sub(r"state revolving funds?", " ", question.lower())
    found = [code for code, (pattern, _) in FILTERS.items() if pattern and re.search(pattern, t)]
    # One scope check for both modes (Astra step 3 re-review, finding 1): an unresolved qualifier phrase,
    # or any word outside the recognised lists, means the question may be narrower than any plan.
    if unresolved_qualifiers(question) or unknown_words(question):
        found.append("other")
    return found


# Positive evidence (Astra step 2 re-review, finding 1): the extract answers only questions whose
# qualifier phrases ("to ...", "for ...", "by ...", "in ...") are all recognised. Any other word in
# such a phrase, such as a named recipient, makes the question narrower than a national total.
KNOWN_WORDS = set("""
the a an of and or this that these those its it our we us all any total totals overall nationwide national
federal government u.s. united america american whole entire country
drinking water clean state states revolving fund funds loan loans srf srfs dwsrf cwsrf capitalization grant grants
program programs epa environmental protection agency assistance listing listings cfda
obligation obligations obligated obligate obligating commit committed commitments award awarded spend spent spending
funding money outlays outlay dollars
fy fiscal year years calendar quarter quarters first second third fourth 1st 2nd 3rd 4th q1 q2 q3 q4
last next recent recently lately around about approximately
recipient recipients located based work performed performance place where projects grantees doing done carried
placename
""".split()) | set(MONTHS) | set(MONTH_ABBR) | {c.lower() for c in POSTAL}
QUALIFIER_PREPS = {"to", "for", "by", "on", "in", "within", "at", "among", "across", "from", "per", "through"}
PHRASE_STOPS = {"were", "was", "is", "are", "be", "been", "did", "do", "does", "got", "get", "gets", "received",
                "receive", "went", "go", "goes", "say", "said", "show", "tell", "give", "and", "compared", "versus",
                "vs", "than", "rose", "fell", "rise", "fall", "change", "changed", "obligate", "obligated", "spend",
                "spent", "between", "during", "of"}


# The offline reader answers only a question whose every word it recognises (Astra step 3 review,
# finding 2): the program, measure, period, place and operation words above, plus ordinary question
# words. Anything else ("Navajo Nation ...", "... first half") might narrow the question, so it is
# declined rather than answered with a broader total. Digits (years, listings) are read elsewhere.
QUESTION_WORDS = set("""
what whats which how much did do does was were is are be been being has have had can could would will
please show tell give me i we you my your their they there here
with between versus vs compare compared comparison than difference differ change changed changes
rise rose risen fall fell fallen grow grew grown increase increased decrease decreased up down
higher lower more less greater smaller same
combined together altogether sum added add
get got gets receive received go went goes provide provided allocate allocated allocation
mean meant reply yes no it is so as well also too
why explain explained plain english simple terms language reason reasons cause caused behind drove led
over during since period periods amount amounts level levels figure figures
s st nd rd th u d c
""".split()) | QUALIFIER_PREPS | PHRASE_STOPS


def unknown_words(question: str) -> bool:
    """True when the question has a word outside every recognised list (logged only as a filter code)."""
    t = question.lower()
    for name in sorted(STATE_CODES, key=len, reverse=True):
        t = re.sub(rf"\b{re.escape(name)}\b", " placename ", t)
    for listing in CATALOG.values():
        t = t.replace(listing.lower(), " ")
    t = re.sub(r"\bq\s?[1-4]\b", " ", t)  # quarters are read (and declined) by find_periods
    return any(w not in KNOWN_WORDS and w not in QUESTION_WORDS for w in re.findall(r"[a-z]+", t))


def unresolved_qualifiers(question: str) -> list[str]:
    """Words in qualifier phrases that are not recognised (logged only as a filter code)."""
    t = question.lower()
    for name in sorted(STATE_CODES, key=len, reverse=True):
        t = re.sub(rf"\b{re.escape(name)}\b", " placename ", t)
    tokens = re.findall(r"\$?[a-z0-9][a-z0-9.'&$,-]*|[?!;:]", t)
    tokens = [x.rstrip(".,'") for x in tokens]
    unknown = []
    for i, tok in enumerate(tokens):
        if tok not in QUALIFIER_PREPS:
            continue
        for word in tokens[i + 1:i + 6]:
            if word in QUALIFIER_PREPS or word in PHRASE_STOPS or word in "?!;:":
                break
            if not (word in KNOWN_WORDS or word in QUESTION_WORDS or re.fullmatch(r"fy'?\d{2,4}|'?\d{1,4}|\d{2}\.\d{3}|\$?[\d,.]+", word)):
                unknown.append(word)
    return unknown


# ---------------------------------------------------------------- interpretation
#
# Every field is a closed code, a number or a boolean, so the model cannot put words in front of
# the user, in a refusal or in the trace (expansion plan 5.1). The application writes all text.

StateCode = Literal[tuple(sorted(POSTAL))]
ListingCode = Literal[tuple(sorted(CATALOG))]
FilterCode = Literal[tuple(FILTERS)]


# What kind of request it is (grounded explanations). Only "why", "explain" and "outcome" requests can
# get the extra explanation step; an ordinary lookup keeps today's path and call count.
REQUEST_OUTCOME = re.compile(
    r"\b(improv\w*|impact\w*|effects?|effective\w*|outcomes?|water quality|public health|benefit\w*|"
    r"accomplish\w*|achiev\w*|make (a|any) difference|made (a|any) difference)\b", re.I)
REQUEST_WHY = re.compile(
    r"\bwhy\b|\breasons?\b|\bcaus(e|ed|es)\b|\bwhat (drove|explains|caused|led to)\b|\bhow come\b|"
    r"\bdrivers?\b|\bdriven\b|\bexplain why\b", re.I)
REQUEST_EXPLAIN = re.compile(
    r"\bexplain\b|\bplain (english|language)\b|\bsimple terms\b|\blayman|\bwhat does .{1,40} mean\b|"
    r"\bwhat (is|are) an? (obligation|outlay)s?\b|\bsomeone who (doesn'?t|does not) know\b", re.I)


def find_request(question: str) -> str:
    """lookup, why, explain or outcome, from the question's own wording (outcome wins, then why)."""
    if REQUEST_OUTCOME.search(question):
        return "outcome"
    if REQUEST_WHY.search(question):
        return "why"
    if REQUEST_EXPLAIN.search(question):
        return "explain"
    return "lookup"


class Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["answerable", "needs_clarification", "unsupported"]
    topic: Literal["dwsrf", "cwsrf", "other", "none"]
    candidate_listings: list[ListingCode]  # Assistance Listings an ambiguous program name could mean
    measure: Literal["obligations", "outlays", "unclear"]
    fiscal_years: list[int]
    year_basis: Literal["fiscal", "calendar", "unclear", "none"]
    states: list[StateCode]  # every state or territory named
    geography_basis: Literal["recipient_location", "place_of_performance", "mixed", "unspecified"]
    quarters: list[int]  # fiscal quarters named (1-4)
    months: list[int]  # calendar months named (1-12)
    operation: Literal["values", "compare_places", "compare_years", "combined"]
    unsupported_filters: list[FilterCode]
    clarification_reason: Literal["none", "ambiguous_program", "missing_program", "ambiguous_place",
                                  "unclear_measure", "unclear_year_basis", "missing_year"]
    request_type: Literal["lookup", "why", "explain", "outcome"]


def _strict_schema() -> dict:
    s = Interpretation.model_json_schema()
    s["additionalProperties"] = False
    s["required"] = list(s["properties"])
    return s


INTERPRETATION_SCHEMA = {"name": "interpretation", "strict": True, "schema": _strict_schema()}


def offline_interpret(question: str) -> Interpretation:
    """Keyword interpreter: free, deterministic, and deliberately literal.

    It is the baseline the model is compared against in the report.
    """
    t = question.lower()
    topic, candidates = program_topic(question)

    if re.search(r"outlay|paid out|disburse|expenditure", t):
        measure = "outlays"
    elif re.search(r"obligat|awarded|commit", t):
        measure = "obligations"
    else:
        measure = "unclear"

    # Every year mentioned is collected, so an unsupported year is never silently dropped.
    years = extract_years(t)
    if "calendar" in t:
        basis = "calendar"
    elif years and re.search(r"\bfy|fiscal", t):
        basis = "fiscal"
    elif years or re.search(r"last year|this year|next year|recent", t):
        basis = "unclear"
    else:
        basis = "none"
    states, ambiguous_places = find_places(question)
    quarters, months = find_periods(question)
    status = "answerable"
    if topic == "none" and not candidates and not re.search(
            r"spend|spent|obligat|fund|grant|money|budget|outlay|cost|award|dollar", t):
        status = "unsupported"
    reason = "ambiguous_program" if candidates else "ambiguous_place" if ambiguous_places else "none"
    request = find_request(question)
    if request == "outcome":
        status = "unsupported"
    return Interpretation(status=status, topic=topic, candidate_listings=candidates, request_type=request,
                          measure=measure, fiscal_years=years, year_basis=basis, states=states,
                          geography_basis=find_basis(question), quarters=quarters, months=months,
                          operation=find_operation(t, states, years),
                          unsupported_filters=find_restrictions(question),
                          clarification_reason=reason)


def question_facts(question: str) -> dict:
    """What the question states explicitly. The model's plan may add detail, never contradict these."""
    t = question.lower()
    quarters, months = find_periods(question)
    states, ambiguous_places = find_places(question)
    topic, candidates = program_topic(question)
    return {
        "outlays": bool(re.search(r"outlay|paid out|disburse|expenditure", t)),
        "topic": topic, "candidates": candidates, "other_program": find_other_topic(question),
        "calendar": "calendar" in t,
        "years": extract_years(t),
        "states": states, "ambiguous_places": ambiguous_places, "basis": find_basis(question),
        "quarters": quarters,
        "months": months,
        "restrictions": find_restrictions(question),
        "request": find_request(question),
    }


def check_plan(interp: Interpretation, question: str) -> tuple[Interpretation, list[str], list[str]]:
    """Compare the model's plan with what the question states.

    Omissions (a year, state, period or restriction the plan left out) are added. Conflicts (the
    plan contradicts the question, or names something the question does not) are replaced by the
    question's own reading and reported, so a wrong plan cannot reach the tools. Reports contain
    only codes, so nothing the model wrote is repeated to the user.
    """
    f = question_facts(question)
    update, added, conflicts = {}, [], []

    def add(field: str, missing: list, label: str):
        if missing:
            update[field] = getattr(interp, field) + missing
            added.extend(f"{label}: {m}" for m in missing)

    add("fiscal_years", [y for y in f["years"] if y not in interp.fiscal_years], "year")
    add("states", [s for s in f["states"] if s not in interp.states], "state")
    add("quarters", [q for q in f["quarters"] if q not in interp.quarters], "quarter")
    add("months", [m for m in f["months"] if m not in interp.months], "month")
    add("unsupported_filters", [r for r in f["restrictions"] if r not in interp.unsupported_filters], "restriction")
    if "fiscal_years" in update and interp.year_basis == "none":
        update["year_basis"] = "fiscal" if re.search(r"\bfy|fiscal", question.lower()) else "unclear"

    if f["outlays"] and interp.measure != "outlays":
        conflicts.append(f"measure: question says outlays, plan says {interp.measure}")
        update["measure"] = "outlays"
    if f["topic"] in ("other", "cwsrf") and interp.topic != f["topic"]:
        conflicts.append(f"program: question says {f['topic']}, plan says {interp.topic}")
        update["topic"] = f["topic"]
    elif f["candidates"] and interp.topic in LIVE_TOPICS:
        conflicts.append(f"program: question names a revolving fund without saying which, plan says {interp.topic}")
        update.update(topic="none", candidate_listings=f["candidates"])
    elif interp.topic == "cwsrf" and f["topic"] != "cwsrf":
        conflicts.append(f"program: plan says cwsrf, question says {f['topic']}")
        update["topic"] = f["topic"]
    if f["calendar"] and interp.year_basis != "calendar":
        conflicts.append(f"year basis: question says calendar year, plan says {interp.year_basis}")
        update["year_basis"] = "calendar"
    if f["basis"] != "unspecified" and interp.geography_basis != f["basis"]:
        conflicts.append(f"location basis: question says {f['basis']}, plan says {interp.geography_basis}")
        update["geography_basis"] = f["basis"]
    # The operation is read from the question's shape. When the question gives a complete pair, values,
    # compare_years and compare_places fetch the same observations, so a disagreement among them takes the
    # question's reading and is recorded. Combined versus separate figures fetches different data, so
    # that disagreement is a conflict. A comparison the question does not complete is kept, and decide
    # asks for the missing side.
    expected = find_operation(question.lower(), f["states"], f["years"])
    if interp.operation != expected:
        if "combined" in (interp.operation, expected):
            conflicts.append(f"operation: question reads as {expected}, plan says {interp.operation}")
            update["operation"] = expected
        elif expected != "values":
            added.append(f"operation: {expected} (plan said {interp.operation}; same figures)")
            update["operation"] = expected
    if f["ambiguous_places"] and interp.clarification_reason != "ambiguous_place" and not interp.states:
        update["clarification_reason"] = "ambiguous_place"
    # The kind of request: the question's wording can add "why", "explain" or "outcome" to a plan that
    # missed it, and an outcome question is never treated as a spending lookup.
    if f["request"] != interp.request_type and (interp.request_type == "lookup" or f["request"] == "outcome"):
        added.append(f"request: {f['request']}")
        update["request_type"] = f["request"]
    invented = {
        "states": [s for s in interp.states if s not in f["states"]],
        "fiscal_years": [y for y in interp.fiscal_years if y not in f["years"]],
        "quarters": [q for q in interp.quarters if q not in f["quarters"]],
        "months": [m for m in interp.months if m not in f["months"]],
    }
    for field, extra in invented.items():
        if extra and not (field == "states" and f["ambiguous_places"]):  # "in me" may be Maine: ask, below
            conflicts.append(f"{field}: plan names {extra}, the question does not")
            update[field] = [x for x in update.get(field, getattr(interp, field)) if x not in extra]
    # Separate state figures follow the order the question names them, not the order the plan lists them.
    states = update.get("states", interp.states)
    if set(states) == set(f["states"]) and states != f["states"]:
        update["states"] = list(f["states"])
    return (interp.model_copy(update=update) if update else interp), added, conflicts


@dataclass
class Decision:
    status: Literal["answered", "needs_clarification", "unsupported"]
    fiscal_years: list[int] = field(default_factory=list)
    message: str = ""  # clarification question or unsupported reason, always written by code


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def clarification_text(reason: str, cov: str, scope: str, candidates: list[str] = (), live_on: bool = False) -> str:
    """The clarifying question for a reason. Program names come from the catalog, not the model."""
    if reason == "ambiguous_program":
        known = [c for c in dict.fromkeys(candidates) if c in CATALOG]
        if len(known) >= 2:
            return (f"Did you mean {_join([f'the {CATALOG[c]} ({c})' for c in known])}? "
                    f"Reply with the program name or its Assistance Listing number. {scope}")
        reason = "missing_program"
    if reason == "missing_program":
        return f"{scope} Which program and fiscal year do you mean?"
    if reason == "ambiguous_place":
        return f"Which place do you mean? Please write the state's full name, for example Maine. {scope}"
    if reason == "unclear_measure":
        return "Do you mean obligations (commitments, the only measure in this dataset) or outlays (payments, not available)?"
    if reason in ("unclear_year_basis", "missing_year"):
        if live_on:
            return (f"Which federal fiscal year do you mean? Fiscal years run October to September; whole years from "
                    f"FY{FIRST_LIVE_FY} to FY{last_complete_fy()} can be answered.")
        return f"Which federal fiscal year do you mean? Fiscal years run October to September; this extract has {cov}."
    if reason == "incomplete_comparison":
        return ("A comparison needs both sides, for example two states in one fiscal year. Which two places, or which "
                "two fiscal years, should be compared?")
    if reason == "incomplete_combination":
        return "A combined total needs two or more states. Which states should be added together, and for which fiscal year?"
    if reason == "conflict":
        return f"Please restate the program, the measure (obligations) and the federal fiscal years you need. {scope}"
    return "Could you say exactly which fiscal years and measure you need?"


FIRST_LIVE_FY = 2008  # USAspending searches start at 2007-10-01

OUTCOME_LIMIT = (
    "Obligations record money the federal government committed to a program, not what the money achieved. "
    "USAspending.gov has no water-quality, public-health or project-completion results, so this assistant cannot "
    "say whether the funding improved them. It can show how obligations changed, for example: How did DWSRF "
    "obligations change from FY2022 to FY2023? EPA and state reports on completed projects are the place to look "
    "for results.")
WHICH_COMPARISON = (
    "Which comparison should I explain? Open a report and choose Explain, or ask again with the program, places "
    "and fiscal years, for example: Explain the change in DWSRF obligations from FY2022 to FY2023 in plain English.")


def last_complete_fy(today: date | None = None) -> int:
    """The latest federal fiscal year (October to September) that has ended. The current one is partial."""
    d = today or date.today()
    return (d.year + 1 if d.month >= 10 else d.year) - 1


def scope_sentence(coverage: tuple[int, ...], live_on: bool) -> str:
    labels = [f"FY{y}" for y in coverage]
    cov = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    if not live_on:
        return f"This assistant covers {TOPIC_NAME} obligations for {cov} only."
    return (f"This assistant answers federal obligations for the Drinking Water (66.468) and Clean Water (66.458) "
            f"State Revolving Funds by federal fiscal year, FY{FIRST_LIVE_FY} to FY{last_complete_fy()}, nationwide "
            f"or by state, from USAspending.gov. Nationwide DWSRF totals for {cov} come from the verified extract.")


def places_interleaved(question: str) -> bool:
    """True when places and years alternate ("California in FY2022 and Texas in FY2023"): the question
    pairs each place with its own year, which a plan of every place for every year would not keep."""
    t = re.sub(r"state revolving funds?", " ", question.lower())
    states = find_places(question)[0]
    names = [n for n, c in STATE_CODES.items() if c in states] + [c.lower() for c in states]
    place = r"\b(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b" if names else r"(?!x)x"
    year = r"\bfy\s?'?\d{2,4}\b|(?<!\d)(?:19|20)\d{2}(?!\d)|'\d{2}\b"
    kinds = ["P" if re.fullmatch(place, m.group(0)) else "Y" for m in re.finditer(f"{place}|{year}", t)]
    groups = [k for n, k in enumerate(kinds) if n == 0 or kinds[n - 1] != k]
    return len(groups) > 2


def decide(i: Interpretation, coverage: tuple[int, ...], other_name: str | None = None,
           conflicts: list[str] = (), live_on: bool = False, question: str = "") -> Decision:
    """Python's rules. Every message is written here; the model's plan only selects among them.

    live_on: the live tools may answer (build step 3). Then states, the CWSRF and fiscal years from
    FY2008 to the last complete year can be requested; without them only the extract answers.
    """
    labels = [f"FY{y}" for y in coverage]
    cov = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    scope = scope_sentence(coverage, live_on)
    ask = lambda reason: Decision("needs_clarification", message=clarification_text(reason, cov, scope, i.candidate_listings, live_on))  # noqa: E731

    if i.request_type == "outcome":  # obligations cannot show what the money achieved (grounded explanations)
        return Decision("unsupported", message=OUTCOME_LIMIT)
    if i.topic == "cwsrf" and not live_on:  # only the live tools can answer the CWSRF
        other_name = other_name or f"The {CATALOG['66.458']} (66.458)"
    if i.topic == "other" or (i.topic == "cwsrf" and not live_on):
        where = "available in this version" if live_on else "in the loaded data"
        return Decision("unsupported", message=f"{other_name or 'The program you asked about'} is not {where}. {scope}")
    if i.request_type == "explain" and ((i.topic == "none" and not i.candidate_listings) or not i.fiscal_years):
        return Decision("needs_clarification", message=WHICH_COMPARISON)  # nothing selected to explain
    if i.topic == "none" and i.status == "unsupported" and not i.candidate_listings:
        return Decision("unsupported", message="That question is not about federal spending in the loaded data. " + scope)
    narrower = ([] if live_on else [f"state: {live.STATE_NAMES[s].removeprefix('the ')} ({s})" for s in i.states]) \
        + [f"quarter: Q{q}" for q in i.quarters] + [f"month: {MONTHS[m - 1].title()}" for m in i.months if 1 <= m <= 12] \
        + [FILTERS[c][1] for c in i.unsupported_filters]
    if narrower:
        lead = "This version reports yearly totals, nationwide or by state" if live_on else "This version reports nationwide yearly totals only"
        return Decision("unsupported", message=f"{lead}, so it cannot apply this filter, breakdown or calculation ({'; '.join(narrower)}). {scope}")
    if i.measure == "outlays":
        source = "The data here are" if live_on else "The extract records"
        return Decision("unsupported", message=f"{source} obligations (commitments to pay), not outlays (payments), so it cannot answer questions about outlays. " + scope)
    if i.year_basis == "calendar":
        return Decision("unsupported", message="Totals are kept by federal fiscal year (October to September), not calendar year. " + scope)
    if live_on and i.year_basis in ("fiscal", "unclear"):
        early = ", ".join(f"FY{y}" for y in i.fiscal_years if y < FIRST_LIVE_FY)
        late = ", ".join(f"FY{y}" for y in i.fiscal_years if y > last_complete_fy())
        if early:
            return Decision("unsupported", message=f"USAspending searches start in FY{FIRST_LIVE_FY}, so {early} cannot be requested. {scope}")
        if late:
            return Decision("unsupported", message=f"{late} has not ended, so there is no full-year total yet. {scope}")
    missing = [y for y in i.fiscal_years if y not in coverage]
    if not live_on and missing and i.year_basis in ("fiscal", "unclear"):
        miss = ", ".join(f"FY{y}" for y in missing)
        return Decision("unsupported", message=f"The extract does not contain {miss}. {scope}")
    if i.topic == "none":
        return ask("ambiguous_program" if i.candidate_listings else "missing_program")
    if i.clarification_reason == "ambiguous_place":  # never fall back to a national total
        return ask("ambiguous_place")
    if i.measure == "unclear":
        return ask("unclear_measure")
    if i.year_basis in ("unclear", "none") or not i.fiscal_years:
        return ask("unclear_year_basis" if i.fiscal_years else "missing_year")
    if conflicts:
        return ask("conflict")
    # A comparison or combined total needs every operand before anything is fetched (Astra step 3 review).
    stated = explicit_operation(question.lower()) if question else None
    if stated == "compare" and i.operation not in ("compare_places", "compare_years"):
        return ask("incomplete_comparison")
    if stated == "combined" and i.operation != "combined":
        return ask("incomplete_combination")
    if len(set(i.states)) > 1 and len(set(i.fiscal_years)) > 1 and question and places_interleaved(question):
        # Declined rather than clarified, so the next question starts fresh (Astra step 3 re-review, finding 2).
        return Decision("unsupported", message=(
            "This question pairs each place with its own fiscal year, but one question can ask only for the same "
            "fiscal years for every place. Please ask about each place and year as a separate question."))
    pair = {"compare_years": len(set(i.fiscal_years)) == 2 and len(set(i.states)) <= 1,
            "compare_places": len(set(i.states)) == 2 and len(set(i.fiscal_years)) == 1}
    if not pair.get(i.operation, True):  # a comparison with a side missing, or more than two sides
        return ask("incomplete_comparison")
    if i.status == "needs_clarification":
        return ask(i.clarification_reason)
    if i.status == "unsupported":
        return Decision("unsupported", message="The loaded data cannot answer that question. " + scope)
    return Decision("answered", fiscal_years=sorted(set(i.fiscal_years)))


# ---------------------------------------------------------------- requested scope (shared with live reports)

DWSRF_PROGRAM = live.Program(assistance_listings=["66.468"], name=live.KNOWN_PROGRAMS["66.468"])
PROGRAMS = {topic: live.Program(assistance_listings=[listing], name=live.KNOWN_PROGRAMS[listing])
            for topic, listing in LIVE_TOPICS.items()}


class ScopeNotPreserved(ValueError):
    """The question asks for something a request plan cannot carry; no plan is made."""


def requested_plan(i: Interpretation) -> live.RequestPlan:
    """The interpretation as a request plan, in the schema live reports use (Astra step 2 review, finding 4).

    A plan is made only when it keeps the whole requested scope: anything it could not carry
    (another program, outlays, calendar years, quarters, months, other filters) refuses.
    """
    program = PROGRAMS.get(i.topic)
    if program is None:
        raise ScopeNotPreserved("only the DWSRF (66.468) and the CWSRF (66.458) can be requested in this version")
    if i.measure != "obligations":
        raise ScopeNotPreserved("only obligations can be requested")
    if i.year_basis != "fiscal" or not i.fiscal_years:
        raise ScopeNotPreserved("a request needs explicit federal fiscal years")
    if i.quarters or i.months:
        raise ScopeNotPreserved("quarters and months cannot be requested in this version")
    if i.geography_basis == "mixed":
        raise ScopeNotPreserved("recipient location and place of performance cannot be combined in one request")
    if i.unsupported_filters:
        raise ScopeNotPreserved("these filters cannot be requested: " + ", ".join(i.unsupported_filters))
    if i.clarification_reason == "ambiguous_place":
        raise ScopeNotPreserved("the place is ambiguous")
    basis = "place_of_performance" if i.geography_basis == "place_of_performance" else "recipient_location"
    states = list(i.states)
    if not states:
        geos = [live.Geography(basis="national")]
    elif i.operation == "combined":  # one total over all the states
        geos = [live.Geography(basis=basis, states=states)]
    else:  # one figure per state; recipient location is the default basis (plan section 6)
        geos = [live.Geography(basis=basis, states=[s]) for s in states]
    try:
        scopes = [live.Scope(program=program, period=live.Period(fiscal_year=y), geography=g)
                  for g in geos for y in sorted(set(i.fiscal_years))]
    except ValidationError:
        raise ScopeNotPreserved("a fiscal year is outside what a request can carry") from None
    plan = live.RequestPlan(operation=i.operation, required_scopes=scopes)
    problem = live.plan_problem(plan)
    if problem:
        raise ScopeNotPreserved(problem)
    return plan


def extract_covers(plan: live.RequestPlan, coverage: tuple[int, ...]) -> bool:
    """The stored extract may answer only national, whole-fiscal-year DWSRF obligations it contains."""
    return plan.operation in ("values", "compare_years") and all(
        s.program == DWSRF_PROGRAM and s.measure == "obligations" and s.geography.basis == "national"
        and s.period.quarter is None and s.period.month is None and s.period.fiscal_year in coverage
        and not s.agency and not s.other_filters for s in plan.required_scopes)


# ---------------------------------------------------------------- tools (evidence by placeholder)

TOOLS = [
    {"type": "function", "function": {
        "name": "get_fiscal_year_totals",
        "description": "Retrieve obligation totals for DWSRF (66.468) by federal fiscal year from the dated USAspending extract. The application keeps the figures; you get confirmation and verification status per year.",
        "parameters": {"type": "object", "additionalProperties": False, "required": ["fiscal_years"],
                       "properties": {"fiscal_years": {"type": "array", "items": {"type": "integer"}}}}}},
    {"type": "function", "function": {
        "name": "get_data_caveats",
        "description": "Source, extract date, coverage, deobligations and data problems for the requested fiscal years.",
        "parameters": {"type": "object", "additionalProperties": False, "required": ["fiscal_years"],
                       "properties": {"fiscal_years": {"type": "array", "items": {"type": "integer"}}}}}},
]


TOOL_NAMES = {t["function"]["name"] for t in TOOLS}


def valid_tool_args(name: str, args, allowed: list[int]) -> list[int] | None:
    """The fiscal years, if the call is a known tool with exactly its own arguments; otherwise None."""
    if name not in TOOL_NAMES or not isinstance(args, dict) or set(args) != {"fiscal_years"}:
        return None
    years = args["fiscal_years"]
    if not isinstance(years, list) or not years or any(type(y) is not int or y not in allowed for y in years):
        return None
    return sorted(set(years))


def run_tool(name: str, args: dict, ds: data.Dataset, allowed: list[int]) -> dict:
    years = valid_tool_args(name, args, allowed)
    if years is None:
        return {"error": f"call get_fiscal_year_totals or get_data_caveats with exactly {{'fiscal_years': [...]}}, "
                         f"a non-empty subset of {allowed}"}
    years = sorted(set(years))
    if name == "get_fiscal_year_totals":
        # The model never sees figures: code writes every factual sentence from these totals.
        return {"years": [{"fiscal_year": y, "retrieved": True, "verified": data.year_summary(ds, y)["verified"]}
                          for y in years],
                "note": "Totals retrieved. The application renders the figures and citations; reply DONE when finished."}
    if name == "get_data_caveats":
        src = ds.source
        return {
            "source": f"{src.get('publisher')}, bulk transaction download retrieved {src.get('retrieved_at_utc', '')[:10]}",
            "coverage": f"action dates {src.get('coverage_start')} to {src.get('coverage_end')}",
            "measure": "obligations only; negative transactions are deobligations and reduce the total",
            "includes_deobligations": {f"FY{y}": data.year_summary(ds, y)["negative_rows"] > 0 for y in years},
            "has_data_problems": {f"FY{y}": bool(data.year_summary(ds, y)["problems"]) for y in years},
        }
    return {"error": f"unknown tool {name}"}


# ---------------------------------------------------------------- placeholders and validation
#
# Every factual sentence is written by code (template_answer). The model writes no answer
# prose at all: a second review showed that even with amounts bound to their years, model
# wording could reverse a finding ("fell" when obligations rose). {fact:FY2022} renders as
# one unit, "$3,139,360,952.00 in FY2022 [1]", so an amount cannot be detached from its year.
# figure_problems() still screens the model's clarifying questions for figures.

PLACEHOLDER = re.compile(r"\{fact:FY(\d{4})\}|\{change:FY(\d{4})-FY(\d{4})\}")
NUMBER_WORDS = re.compile(
    r"\b(zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|"
    r"hundred|thousand|million|billion|trillion|percent|half|double[sd]?|doubling|triple[sd]?|twice|thrice)\b", re.I)


def figure_problems(text: str, allowed_years: list[int], years_in_text: bool = False) -> list[str]:
    """Reasons a model-written text may not be shown. Empty list means it passes.

    Answers (years_in_text=False): no digits at all outside placeholders, so no year label
    can be put next to the wrong fact. Clarifying questions (years_in_text=True): four-digit
    years are allowed, any other figure is not.
    """
    problems = []
    for y1, a, b in PLACEHOLDER.findall(text):
        for y in ([y1] if y1 else [a, b]):
            if int(y) not in allowed_years:
                problems.append(f"placeholder for FY{y}, which was not answered")
    bare = PLACEHOLDER.sub(" ", text)
    for m in re.finditer(r"\{[^}]*\}", bare):
        problems.append(f"unknown placeholder {m.group(0)}")
    bare = re.sub(r"\{[^}]*\}", " ", bare)
    for m in re.finditer(r"(?:FY\s?)?\d+(?:[,.]\d+)*", bare):
        tok = m.group(0)
        digits = re.sub(r"\D", "", tok)
        is_year = len(digits) == 4 and tok.replace("FY", "").strip() == digits
        if is_year and years_in_text:
            continue
        problems.append(f"year label outside a fact placeholder: '{tok}'" if is_year
                        else f"figure not produced by code: '{tok}'")
    if "$" in bare or "%" in bare:
        problems.append("currency or percent sign outside a placeholder")
    for m in NUMBER_WORDS.finditer(bare):
        problems.append(f"number word '{m.group(0)}'")
    return problems


def verification_suffix(years: list[int], ds: data.Dataset) -> str:
    """Added by code to every answer, model-written or not."""
    unverified = [f"FY{y}" for y in years if not data.year_summary(ds, y)["verified"]]
    return f" Not independently verified: {', '.join(unverified)}." if unverified else ""


def template_answer(years: list[int], ds: data.Dataset) -> str:
    """Fixed wording used offline and whenever model text is rejected."""
    parts = [f"{{fact:FY{y}}}" for y in years]
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    text = f"Federal obligations for the {TOPIC_NAME}, Assistance Listing 66.468, were {joined}."
    if len(years) >= 2:
        text += f" The change was {{change:FY{years[0]}-FY{years[-1]}}}."
    if any(data.year_summary(ds, y)["negative_rows"] for y in years):
        text += " Totals are net of deobligations (negative transactions), which are included."
    return text


def render(text: str, ds: data.Dataset, years: list[int]) -> str:
    cite_no = {y: n for n, y in enumerate(years, start=1)}

    def sub(m: re.Match) -> str:
        if m.group(1):  # fact: amount, year and citation always together
            y = int(m.group(1))
            return f"{data.money(data.year_summary(ds, y)['total'])} in FY{y} [{cite_no[y]}]"
        fa, fb = int(m.group(2)), int(m.group(3))
        a, b = data.year_summary(ds, fa), data.year_summary(ds, fb)
        diff = b["total"] - a["total"]
        s = ("+" if diff >= 0 else "") + data.money(diff)
        if a["total"] != 0:
            pct = (diff / a["total"] * 100).quantize(Decimal("0.1"))
            s += f" ({'+' if pct >= 0 else ''}{pct}%)"
        return f"{s} from FY{fa} to FY{fb}"

    return re.sub(r"\s+", " ", PLACEHOLDER.sub(sub, text)).strip()


# ---------------------------------------------------------------- model client

class ModelClient(Protocol):
    def complete(self, messages: list[dict], tools: list[dict] | None = None,
                 response_format: dict | None = None) -> dict:
        """Return {"content": str | None, "tool_calls": [{"id", "name", "arguments"}]}."""

    def moderate(self, text: str) -> dict:
        """Return {"flagged": bool, "categories": [str]} (the input moderation guardrail)."""


class CallCapReached(Exception):
    pass


class CappedModel:
    """Wraps a client and enforces the per-run model-call cap."""

    def __init__(self, client: ModelClient, cap: int):
        self.client, self.cap, self.calls = client, cap, 0

    def complete(self, *args, **kwargs) -> dict:
        if self.calls >= self.cap:
            raise CallCapReached(f"per-run cap of {self.cap} model calls reached")
        self.calls += 1
        return self.client.complete(*args, **kwargs)


class OpenAIClient:
    MODERATION_MODEL = "omni-moderation-latest"  # OpenAI's moderation endpoint is free to use

    def __init__(self, api_key: str, model: str):
        from openai import OpenAI  # imported lazily so offline use needs no key

        self.client, self.model = OpenAI(api_key=api_key, timeout=60), model

    def complete(self, messages, tools=None, response_format=None) -> dict:
        kwargs = {"model": self.model, "messages": messages, "max_completion_tokens": 2000}
        if tools:
            kwargs["tools"] = tools
        if response_format:
            kwargs["response_format"] = {"type": "json_schema", "json_schema": response_format}
        msg = self.client.chat.completions.create(**kwargs).choices[0].message
        return {"content": msg.content,
                "tool_calls": [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments}
                               for c in (msg.tool_calls or [])]}

    def moderate(self, text: str) -> dict:
        """{"flagged": bool, "categories": [names]} from the moderation endpoint (input guardrail)."""
        r = self.client.moderations.create(model=self.MODERATION_MODEL, input=text).results[0]
        cats = r.categories.model_dump(by_alias=True) if getattr(r, "categories", None) is not None else {}
        # `flagged` is passed through as sent: anything but a boolean is inconclusive (guardrails.moderate).
        return {"flagged": getattr(r, "flagged", None), "categories": sorted(k for k, v in cats.items() if v)}


# ---------------------------------------------------------------- one run

def fetch_live(plan: live.RequestPlan, tools: Tools, trace: list[dict]) -> tuple[list, str]:
    """Fetch every required scope with the obligations tool, one request per scope (plan section 4).

    Returns (evidence pairs, "") or ([], a code-written reason) as soon as one request fails: a
    partial answer is never given. The trace records each scope's label and result, no amounts.
    """
    evidence = []
    for n, s in enumerate(plan.required_scopes, start=1):
        step = {"step": "tool_call", "technique": "government API tool (govtools)", "by": "code",
                "tool": "get_obligations", "arguments": {"scope": live.scope_label(s)}}
        try:
            ev, via = tools.fetch(s, f"C{n}")
        except (ToolError, live.NotRepresentable) as e:
            trace.append({**step, "result": {"error": str(e)}})
            return [], f"USAspending did not return a usable result for {live.scope_label(s)} ({e}), so no figures are shown."
        if via == "mcp":
            step["technique"] = "government API tool (govtools MCP server)"
        step["via"] = via
        trace.append({**step, "result": {"retrieved": True, "citation_id": ev.citation_id,
                                         "retrieved_at_utc": ev.retrieved_at_utc, "response_sha256": ev.sha256}})
        evidence.append((s, ev))
    return evidence, ""


def model_message(question: str, prior_question: str = "", prior_clarification: str = "") -> str:
    """The user text every model call in a run receives (and so the text moderation must check):
    the question, or for a reply to a clarification the whole exchange."""
    if not prior_question:
        return question
    return (f"Original question: {prior_question}\nAssistant asked: {prior_clarification}\n"
            f"Researcher's reply: {question}")


def run_question(question: str, ds: data.Dataset, model: CappedModel | None = None,
                 prior_question: str = "", prior_clarification: str = "",
                 tools: Tools | None = None, max_tool_calls: int = 6) -> dict:
    """Answer one question. `model` None means offline mode. `tools` None means the live tools
    are off, so only the verified extract can answer.

    When the question replies to a clarification, the model sees the whole exchange;
    the offline interpreter sees the original question plus the reply (not our own
    clarifying question, whose wording mentions the alternatives).
    """
    trace: list[dict] = []
    full_q = model_message(question, prior_question, prior_clarification)
    combined = f"{prior_question} {question}" if prior_question else question
    conflicts: list[str] = []

    # 1. interpret
    interp = None
    if model:
        try:
            resp = model.complete(
                [{"role": "system", "content": INTERPRET_PROMPT}, {"role": "user", "content": full_q}],
                response_format=INTERPRETATION_SCHEMA)
            interp = Interpretation.model_validate_json(resp["content"] or "")
            trace.append({"step": "interpret", "technique": "structured output + clarification prompt",
                          "by": "model", "interpretation": interp.model_dump()})
        except ValidationError as e:  # report field paths and error types only, never the model's text
            where = sorted({f"{'.'.join(map(str, err['loc']))}: {err['type']}" for err in e.errors()})[:5]
            trace.append({"step": "interpret", "by": "model", "rejected": "output did not match schema (" + "; ".join(where) + ")"})
        except ValueError:
            trace.append({"step": "interpret", "by": "model", "rejected": "output did not match schema (not valid JSON)"})
        except CallCapReached as e:
            trace.append({"step": "interpret", "by": "model", "rejected": str(e)})
    if interp is None:
        interp = offline_interpret(combined)
        trace.append({"step": "interpret", "technique": "keyword rules (offline baseline)",
                      "by": "code", "interpretation": interp.model_dump()})
    else:
        interp, added, conflicts = check_plan(interp, combined)
        trace.append({"step": "check_plan", "by": "code", "added_from_question": added, "conflicts": conflicts})

    # 2. decide
    live_on = tools is not None
    decision = decide(interp, ds.coverage_years, find_other_topic(combined), conflicts, live_on, combined)
    plan, route = None, None
    if decision.status == "answered":
        # Only a plan that keeps the whole question is used. The verified extract answers exactly the
        # scopes it covers (national, whole-year DWSRF obligations); the live tools answer the rest.
        try:
            plan = requested_plan(interp)
        except ScopeNotPreserved as e:
            plan, reason = None, f"This version cannot answer a question of this scope: {e}."
        if plan is not None and extract_covers(plan, ds.coverage_years):
            route = "extract"
        elif not live_on:
            decision = Decision("unsupported", message="The stored extract cannot answer a question of this scope.")
        elif plan is None:
            decision = Decision("unsupported", message=reason)
        elif len(plan.required_scopes) > max_tool_calls:  # declined up front, never answered in part
            decision = Decision("unsupported", message=(
                f"Answering this would take {len(plan.required_scopes)} USAspending requests, more than the limit of "
                f"{max_tool_calls} per question. Please ask about fewer states or years."))
        else:
            route = "live"
    trace.append({"step": "decide", "by": "code", "status": decision.status,
                  "fiscal_years": decision.fiscal_years, "route": route})
    calls = lambda: model.calls if model else 0  # noqa: E731
    if decision.status != "answered":
        return {"status": decision.status, "message": decision.message, "years": [], "combined_question": combined,
                "answer": None, "trace": trace, "request_type": interp.request_type, "model_calls": calls()}

    if route == "live":  # 3. retrieve with the government tools; code writes the report (app/live.py)
        evidence, problem = fetch_live(plan, tools, trace)
        if problem:
            return {"status": "unsupported", "route": "live", "message": problem, "years": [], "combined_question": combined,
                    "answer": None, "plan": plan, "evidence": [], "trace": trace, "request_type": interp.request_type, "model_calls": calls()}
        return {"status": "answered", "route": "live", "message": "", "years": [], "combined_question": combined,
                "answer": None, "plan": plan, "evidence": evidence, "trace": trace, "request_type": interp.request_type, "model_calls": calls()}

    years = decision.fiscal_years

    # 3. retrieve: the model must fetch the totals for every year with its own tool call
    covered: set[int] = set()
    if model:
        messages = [{"role": "system", "content": RETRIEVE_PROMPT},
                    {"role": "user", "content": f"Question: {full_q}\nFiscal years to retrieve: {years}"}]
        try:
            while True:
                resp = model.complete(messages, tools=TOOLS)
                if not resp["tool_calls"]:
                    break  # any prose the model adds is ignored
                messages.append({"role": "assistant", "content": resp["content"], "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in resp["tool_calls"]]})
                for c in resp["tool_calls"]:
                    try:
                        args = json.loads(c["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    result = run_tool(c["name"], args, ds, years)
                    checked = valid_tool_args(c["name"], args, years)
                    # The visible trace holds validated fields only, never the model's raw arguments.
                    trace.append({"step": "tool_call", "technique": "tool calling", "by": "model",
                                  "tool": c["name"] if c["name"] in TOOL_NAMES else "unknown tool",
                                  "arguments": {"fiscal_years": checked} if checked else "rejected: not the tool's exact arguments",
                                  "result": result})
                    if c["name"] == "get_fiscal_year_totals" and checked:
                        covered |= set(checked)
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result)})
                if set(years) <= covered:
                    break  # every requested year is retrieved: no further model call is needed
        except CallCapReached as e:
            trace.append({"step": "retrieve", "by": "model", "stopped": str(e)})

    tool_fallback = bool(model) and not set(years) <= covered
    if not model or tool_fallback:
        result = run_tool("get_fiscal_year_totals", {"fiscal_years": years}, ds, years)
        step = {"step": "tool_call", "by": "code", "tool": "get_fiscal_year_totals",
                "arguments": {"fiscal_years": years}, "result": result}
        if tool_fallback:
            missing = sorted(set(years) - covered)
            step["fallback"] = f"the model did not retrieve totals for {', '.join(f'FY{y}' for y in missing)}"
        trace.append(step)

    # 4. write (code only) and 5. render
    text = template_answer(years, ds) + verification_suffix(years, ds)
    trace.append({"step": "write", "by": "code", "template": True})
    return {"status": "answered", "message": "", "years": years, "combined_question": combined,
            "answer": render(text, ds, years), "evidence_by": "code" if (tool_fallback or not model) else "model",
            "tool_fallback": tool_fallback, "trace": trace, "request_type": interp.request_type, "model_calls": model.calls if model else 0}
