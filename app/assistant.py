"""Turn a researcher's question into a cited, verified answer.

Pipeline for one question (a "run"):
  1. interpret  - model mode: one structured-output call (INTERPRET_PROMPT + JSON schema).
                  offline mode: a keyword interpreter that fills the same fields.
  2. decide     - plain Python rules turn the interpretation into answer / clarify / unsupported.
                  Python, not the model, has the final say on coverage.
  3. retrieve   - model mode: the model calls tools that return evidence *by placeholder*.
                  offline mode: Python calls the same tool functions directly.
  4. write      - model mode: the model writes 2-3 sentences using placeholders only.
                  The text is rejected if it contains any figure the code did not produce;
                  the run then falls back to the fixed template (and says so in the trace).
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
from .prompts import ANSWER_PROMPT, INTERPRET_PROMPT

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
    unsupported_filters: list[str]  # e.g. "state: California"; this version has nationwide totals only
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
                          unsupported_filters=find_filters(t),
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


def find_filters(t: str) -> list[str]:
    """Filters or breakdowns the question asks for. This version answers nationwide yearly totals only."""
    t = re.sub(r"state revolving funds?", " ", t)  # the program name contains "state"
    found = [f"state: {s.title()}" for s in STATES if re.search(rf"\b{s}\b", t)]
    found += [f"breakdown: {m}" for m in sorted(set(re.findall(BREAKDOWNS, t)))]
    return found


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
        return Decision("unsupported", message=f"This version reports nationwide yearly totals only, so it cannot apply this filter or breakdown ({what}). {scope}")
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
        "description": "Obligation totals for DWSRF (66.468) by federal fiscal year, from the dated USAspending extract. Returns a fact placeholder per year (amount, year and citation together), the direction of change, and whether each total was independently verified.",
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
        sums = {y: data.year_summary(ds, y) for y in years}
        out = {"years": [{
            "fiscal_year": y, "fact": f"{{fact:FY{y}}}", "verified": sums[y]["verified"],
            "verification_note": "verified against USAspending" if sums[y]["verified"] else "NOT verified",
        } for y in years]}
        if len(years) >= 2:
            a, b = years[0], years[-1]
            diff = sums[b]["total"] - sums[a]["total"]
            out["change"] = {"placeholder": f"{{change:FY{a}-FY{b}}}",
                             "direction": "increase" if diff > 0 else "decrease" if diff < 0 else "no change"}
        return out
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
# The model never places an amount, a year label or a citation by itself. It can only
# insert {fact:FY2022}, which Python renders as one unit: "$3,139,360,952.00 in FY2022 [1]",
# and {change:FY2022-FY2023}. So an amount can never be attached to the wrong year.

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


def missing_facts(text: str, years: list[int]) -> list[str]:
    return [f"FY{y} fact missing" for y in years if f"{{fact:FY{y}}}" not in text]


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

    # 2. decide
    decision = decide(interp, ds.coverage_years, model_text_ok=clar_ok if model else (lambda s: True))
    trace.append({"step": "decide", "by": "code", "status": decision.status,
                  "fiscal_years": decision.fiscal_years})
    if decision.status != "answered":
        return {"status": decision.status, "message": decision.message, "years": [], "combined_question": combined,
                "answer": None, "trace": trace, "model_calls": model.calls if model else 0}

    years = decision.fiscal_years

    # 3 + 4. retrieve with tools and write
    text = None
    if model:
        messages = [{"role": "system", "content": ANSWER_PROMPT},
                    {"role": "user", "content": f"Question: {full_q}\nAnswer for fiscal years: {years}"}]
        try:
            while True:
                resp = model.complete(messages, tools=TOOLS)
                if not resp["tool_calls"]:
                    text = resp["content"] or ""
                    break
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
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result)})
        except CallCapReached as e:
            trace.append({"step": "write", "by": "model", "rejected": str(e)})
            text = None
        if text is not None:
            problems = figure_problems(text, years) + missing_facts(text, years)
            trace.append({"step": "validate", "by": "code", "model_text": text,
                          "accepted": not problems, "problems": problems})
            if problems:
                text = None
    else:
        result = run_tool("get_fiscal_year_totals", {"fiscal_years": years}, ds, years)
        trace.append({"step": "tool_call", "by": "code", "tool": "get_fiscal_year_totals",
                      "arguments": {"fiscal_years": years}, "result": result})

    used_template = text is None
    if used_template:
        text = template_answer(years, ds)
        trace.append({"step": "write", "by": "code", "template": True})
    text += verification_suffix(years, ds)

    # 5. render
    return {"status": "answered", "message": "", "years": years, "combined_question": combined,
            "answer": render(text, ds, years), "answer_template": text, "used_template": used_template,
            "trace": trace, "model_calls": model.calls if model else 0}
