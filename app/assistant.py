"""Turn a researcher's question into a cited, verified answer.

Pipeline for one question (a "run"):
  1. interpret  - model mode: one structured-output call (INTERPRET_PROMPT + JSON schema).
                  offline mode: a keyword interpreter that fills the same fields.
  2. decide     - model mode first adds any year or restriction named in the question that the
                  model's plan left out. Then plain Python rules turn the interpretation
                  into answer / clarify / unsupported.
                  Python, not the model, has the final say on coverage.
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

from pydantic import BaseModel, ValidationError

from . import data
from .prompts import INTERPRET_PROMPT, RETRIEVE_PROMPT

TOPIC_NAME = "Drinking Water State Revolving Fund (DWSRF)"
DWSRF_TERMS = ["drinking water", "dwsrf", "66.468", "this program", "the program"]
CANDIDATES = Path(__file__).resolve().parents[1] / "data" / "candidate_topics.json"
# Programs we recognise but did not load. Clean Water SRF is listed because it is the
# question most easily confused with ours; the rest come from the earlier build's
# provisional taxonomy (see data/candidate_topics.json for provenance).
EXTRA_OTHER = {"clean water state revolving fund": "Clean Water State Revolving Fund (66.458)",
               "clean water srf": "Clean Water State Revolving Fund (66.458)"}


# ---------------------------------------------------------------- interpretation

class Interpretation(BaseModel):
    status: Literal["answerable", "needs_clarification", "unsupported"]
    topic: Literal["dwsrf", "other", "none"]
    other_topic_name: str
    measure: Literal["obligations", "outlays", "unclear"]
    fiscal_years: list[int]
    year_basis: Literal["fiscal", "calendar", "unclear", "none"]
    unsupported_filters: list[str]  # e.g. "state: California", "calculation: average"; nationwide totals only
    clarification_question: str
    reason: str


def _strict_schema() -> dict:
    s = Interpretation.model_json_schema()
    s["additionalProperties"] = False
    s["required"] = list(s["properties"])
    return s


INTERPRETATION_SCHEMA = {"name": "interpretation", "strict": True, "schema": _strict_schema()}


def _candidate_topics() -> list[dict]:
    if not CANDIDATES.exists():
        return []
    return json.loads(CANDIDATES.read_text(encoding="utf-8"))["topics"]


def find_other_topic(text: str) -> str | None:
    t = text.lower()
    for k, name in EXTRA_OTHER.items():
        if k in t:
            return name
    for topic in _candidate_topics():
        for alias in [topic["name"], *topic["aliases"]]:
            if re.search(r"\b" + re.escape(alias.lower()) + r"\b", t):
                return f"{topic['name']} (candidate topic {topic['topic_id']}, not loaded)"
    return None


def offline_interpret(question: str) -> Interpretation:
    """Keyword interpreter: free, deterministic, and deliberately literal.

    It is the baseline the model is compared against in the report.
    """
    t = question.lower()
    other = find_other_topic(t)
    if any(term in t for term in DWSRF_TERMS) and not other:
        topic = "dwsrf"
    elif other:
        topic = "other"
    else:
        topic = "none"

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
    status, reason = "answerable", ""
    if topic == "none" and not re.search(r"spend|spent|obligat|fund|grant|money|budget|outlay|cost|award|dollar", t):
        status, reason = "unsupported", "That question is not about federal spending."
    return Interpretation(status=status, topic=topic, other_topic_name=other or "",
                          measure=measure, fiscal_years=years, year_basis=basis,
                          unsupported_filters=find_restrictions(question),
                          clarification_question="", reason=reason)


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


STATES = ["alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
          "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
          "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
          "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
          "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
          "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
          "west virginia", "wisconsin", "wyoming", "district of columbia", "puerto rico", "guam"]
BREAKDOWNS = r"\b(by state|per state|each state|which states?|by recipient|recipients?|county|counties|city|cities|tribes?|tribal|congressional district|zip code|by month|per month|monthly|quarterly)\b"
POSTAL = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
          "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND",
          "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
          "PR", "GU"}
# Calculations this version does not do. It reports one thing: nationwide yearly totals
# (and the change between them). Anything else is declined rather than answered with a total.
CALCULATIONS = [
    (r"\baverage|\bmean\b|\bmedian\b|\bper (award|grant|recipient|transaction|project|capita|person|resident)\b",
     "calculation: average or per-unit figure"),
    (r"\b(largest|biggest|smallest|highest|lowest|top \w+|rank\w*|most|least)\b", "calculation: ranking"),
    (r"\bhow many\b|\bnumber of\b|\bcount of\b", "calculation: count"),
    (r"\bshare of\b|\bproportion\b|\bratio\b|\bper ?cent of\b", "calculation: share or ratio"),
]


def find_restrictions(question: str) -> list[str]:
    """Filters, breakdowns and calculations named in the question (original casing).

    Used by the offline interpreter, and checked against the model's plan so a model
    that leaves out "in CA" or "average" cannot turn the question into a plain total.
    """
    t = re.sub(r"state revolving funds?", " ", question.lower())  # the program name contains "state"
    found = [f"state: {s.title()}" for s in STATES if re.search(rf"\b{s}\b", t)]
    if not question.isupper():  # in an all-caps question, IN/OR/ME are ordinary words
        found += [f"state: {c}" for c in sorted(set(re.findall(r"\b([A-Z]{2})\b", question)) & POSTAL)]
    found += [f"breakdown: {m}" for m in sorted(set(re.findall(BREAKDOWNS, t)))]
    found += [label for pattern, label in CALCULATIONS if re.search(pattern, t)]
    return found


def check_plan(interp: Interpretation, question: str) -> tuple[Interpretation, list[str]]:
    """Add explicit years and restrictions from the question that the model's plan left out."""
    added = []
    missing_r = [r for r in find_restrictions(question) if r not in interp.unsupported_filters]
    missing_y = [y for y in extract_years(question.lower()) if y not in interp.fiscal_years]
    update = {}
    if missing_r:
        update["unsupported_filters"] = interp.unsupported_filters + missing_r
        added += missing_r
    if missing_y:
        update["fiscal_years"] = sorted(set(interp.fiscal_years) | set(missing_y))
        if interp.year_basis == "none":
            update["year_basis"] = "fiscal" if re.search(r"\bfy|fiscal", question.lower()) else "unclear"
        added += [f"year: {y}" for y in missing_y]
    return (interp.model_copy(update=update) if update else interp), added


@dataclass
class Decision:
    status: Literal["answered", "needs_clarification", "unsupported"]
    fiscal_years: list[int] = field(default_factory=list)
    message: str = ""  # clarification question or unsupported reason


def decide(i: Interpretation, coverage: tuple[int, ...], model_text_ok=lambda s: True) -> Decision:
    """Python's rules. The model's own status and wording are used only where these rules allow."""
    labels = [f"FY{y}" for y in coverage]
    cov = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    scope = f"This assistant covers {TOPIC_NAME} obligations for {cov} only."
    own = lambda text, default: text if text and model_text_ok(text) else default  # noqa: E731

    if i.topic == "other":
        name = i.other_topic_name or "that program"
        return Decision("unsupported", message=f"{name} is not in the loaded data. {scope}")
    if i.unsupported_filters:
        what = "; ".join(i.unsupported_filters)
        return Decision("unsupported", message=f"This version reports nationwide yearly totals only, so it cannot apply this filter, breakdown or calculation ({what}). {scope}")
    if i.measure == "outlays":
        return Decision("unsupported", message="The extract records obligations (commitments to pay), not outlays (payments), so it cannot answer questions about outlays. " + scope)
    if i.year_basis == "calendar":
        return Decision("unsupported", message="Totals are kept by federal fiscal year (October to September), not calendar year. " + scope)
    missing = [y for y in i.fiscal_years if y not in coverage]
    if missing and i.year_basis in ("fiscal", "unclear"):
        miss = ", ".join(f"FY{y}" for y in missing)
        return Decision("unsupported", message=f"The extract does not contain {miss}. {scope}")
    if i.topic == "none" and i.status == "unsupported":
        return Decision("unsupported", message=own(i.reason, "That question is not about federal spending in the loaded data.") + " " + scope)

    if i.topic == "none":
        return Decision("needs_clarification", message=own(i.clarification_question, f"{scope} Which program and fiscal year do you mean?"))
    if i.measure == "unclear":
        return Decision("needs_clarification", message=own(i.clarification_question, "Do you mean obligations (commitments, the only measure in this dataset) or outlays (payments, not available)?"))
    if i.year_basis in ("unclear", "none") or not i.fiscal_years:
        return Decision("needs_clarification", message=own(i.clarification_question, f"Which federal fiscal year do you mean? Fiscal years run October to September; this extract has {cov}."))
    if i.status == "needs_clarification":
        return Decision("needs_clarification", message=own(i.clarification_question, "Could you say exactly which fiscal years and measure you need?"))
    if i.status == "unsupported":
        return Decision("unsupported", message=own(i.reason, "The loaded data cannot answer that question.") + " " + scope)
    return Decision("answered", fiscal_years=sorted(set(i.fiscal_years)))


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


def run_tool(name: str, args: dict, ds: data.Dataset, allowed: list[int]) -> dict:
    years = args.get("fiscal_years")
    if not isinstance(years, list) or not years or any(y not in allowed for y in years):
        return {"error": f"fiscal_years must be a non-empty subset of {allowed}"}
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


# ---------------------------------------------------------------- one run

def run_question(question: str, ds: data.Dataset, model: CappedModel | None = None,
                 prior_question: str = "", prior_clarification: str = "") -> dict:
    """Answer one question. `model` None means offline mode.

    When the question replies to a clarification, the model sees the whole exchange;
    the offline interpreter sees the original question plus the reply (not our own
    clarifying question, whose wording mentions the alternatives).
    """
    trace: list[dict] = []
    if prior_question:
        full_q = (f"Original question: {prior_question}\nAssistant asked: {prior_clarification}\n"
                  f"Researcher's reply: {question}")
        combined = f"{prior_question} {question}"
    else:
        full_q = combined = question
    clar_ok = lambda s: not figure_problems(s, [], years_in_text=True)  # noqa: E731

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
        except (ValidationError, ValueError) as e:
            trace.append({"step": "interpret", "by": "model", "rejected": f"output did not match schema: {str(e)[:200]}"})
        except CallCapReached as e:
            trace.append({"step": "interpret", "by": "model", "rejected": str(e)})
    if interp is None:
        interp = offline_interpret(combined)
        trace.append({"step": "interpret", "technique": "keyword rules (offline baseline)",
                      "by": "code", "interpretation": interp.model_dump()})
    else:
        interp, added = check_plan(interp, combined)
        trace.append({"step": "check_plan", "by": "code", "added_from_question": added})

    # 2. decide
    decision = decide(interp, ds.coverage_years, model_text_ok=clar_ok if model else (lambda s: True))
    trace.append({"step": "decide", "by": "code", "status": decision.status,
                  "fiscal_years": decision.fiscal_years})
    if decision.status != "answered":
        return {"status": decision.status, "message": decision.message, "years": [], "combined_question": combined,
                "answer": None, "trace": trace, "model_calls": model.calls if model else 0}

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
                    trace.append({"step": "tool_call", "technique": "tool calling", "by": "model",
                                  "tool": c["name"], "arguments": args, "result": result})
                    if c["name"] == "get_fiscal_year_totals" and "error" not in result:
                        covered |= set(args["fiscal_years"])
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result)})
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
            "tool_fallback": tool_fallback, "trace": trace, "model_calls": model.calls if model else 0}
