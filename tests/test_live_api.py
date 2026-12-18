"""Live answers through /api/ask (expansion plan build step 3). Offline: recorded USAspending responses."""

import json
import re

import pytest

from app import assistant
from app.main import Settings
from govtools.http import RecordedTransport, ToolError
from tests.conftest import FIXTURES, GOOD_TEXT, final, interp, login, tool_call
from tests.test_live_reports import QUESTION as ADAM_Q
from tests.test_live_reports import doc_example, no_figures

CWSRF_Q = "What were Clean Water State Revolving Fund obligations in FY2023?"


def ask(c, h, q, **kw):
    return c.post("/api/ask", headers=h, json={"question": q, **kw}).json()


def tool_calls(rep):
    return [t for t in rep["trace"] if t["step"] == "tool_call"]


def scopes(rep):
    return [s for s in rep.get("request_plan", {}).get("required_scopes", [])]


@pytest.fixture
def live_client(make_client):
    c = make_client(live=True)
    return c, login(c)


# ---------------------------------------------------------------- answers

def test_adams_question_is_answered_live_exactly_as_the_lovable_example(live_client):
    c, h = live_client
    rep = ask(c, h, ADAM_Q, use_model=False)
    doc = doc_example(1)
    assert rep["report_kind"] == "live" and rep["status"] == "answered" and rep["mode"] == "offline"
    for key in ("answer", "request_plan", "observations", "comparison", "chart"):
        assert rep[key] == doc[key], key
    assert [t["tool"] for t in tool_calls(rep)] == ["get_obligations"] * 2 and rep["tool_calls"] == 2
    detail = c.get(f"/api/reports/{rep['report_id']}/citations/C2", headers=h).json()
    assert detail["response_sha256"].startswith("4083af25") and detail["observations"][0]["amount"] == "477261000.00"
    assert c.get(f"/api/reports/{rep['report_id']}", headers=h).json()["observations"] == rep["observations"]


def test_the_second_program_is_answered_live(live_client):
    c, h = live_client
    rep = ask(c, h, CWSRF_Q, use_model=False)
    assert rep["report_kind"] == "live" and rep["status"] == "answered"
    assert rep["answer"] == ("Federal obligations for the Clean Water State Revolving Fund (CWSRF), Assistance Listing "
                             "66.458, nationwide were $2,619,834,180.00 in FY2023 [C1].")
    [o] = rep["observations"]
    assert o["amount"] == "2619834180.00" and o["check"]["status"] == "not_checked"
    assert [b["observation_id"] for b in rep["chart"]["bars"]] == ["O1"]
    detail = c.get(f"/api/reports/{rep['report_id']}/citations/C1", headers=h).json()
    assert detail["response_sha256"].startswith("0838b044") and detail["request_body"]["filters"]["program_numbers"] == ["66.458"]


def test_combined_states_take_one_request(live_client):
    c, h = live_client
    rep = ask(c, h, "DWSRF obligations to recipients in California and Texas combined in FY2023", use_model=False)
    assert rep["status"] == "answered" and len(tool_calls(rep)) == 1
    assert [o["amount"] for o in rep["observations"]] == ["790377922.00"]
    assert rep["observations"][0]["check"]["status"] == "matched"


def test_the_model_path_answers_live_with_one_model_call(make_client):
    c = make_client(live=True, scripts=[[interp(topic="cwsrf", fiscal_years=[2023])]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, CWSRF_Q)
    assert rep["mode"] == "model" and rep["model_calls"] == 1 and rep["status"] == "answered"
    assert rep["observations"][0]["amount"] == "2619834180.00"


def test_the_reference_question_still_uses_the_verified_extract(live_client):
    c, h = live_client
    rep = ask(c, h, "How much did the federal government obligate for the Drinking Water State Revolving Fund in "
                    "FY2022 and FY2023?", use_model=False)
    assert rep["report_kind"] == "extract" and rep["status"] == "answered" and tool_calls(rep)
    assert all(t["tool"] == "get_fiscal_year_totals" for t in tool_calls(rep))
    assert "$5,733,901,617.00 in FY2023" in rep["answer"]


# ---------------------------------------------------------------- scope is kept or the question declined

@pytest.mark.parametrize("q", ["what were dwsrf obligations in ca in fy2023?", "DWSRF OBLIGATIONS IN CALIFORNIA IN FY2023?"])
def test_a_state_question_after_a_timeout_gets_that_state_never_the_national_total(make_client, q):
    def timeout(_messages):
        raise TimeoutError("simulated model timeout")

    c = make_client(live=True, scripts=[[timeout]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q)
    assert rep["mode"] == "offline" and rep["report_kind"] == "live" and rep["status"] == "answered"
    assert [s["geography"] for s in scopes(rep)] == [{"basis": "recipient_location", "states": ["CA"]}]
    assert rep["observations"][0]["amount"] == "313116922.00"


@pytest.mark.parametrize("q", ["DWSRF obligations to the Navajo Nation in FY2023?", "DWSRF obligations Jan. of FY2023?",
                               "DWSRF obligations by award in FY2023?", "DWSRF obligations in me in FY2023?",
                               "DWSRF obligations in Q1 of FY2023 in California",
                               "DWSRF obligations to recipients in California doing work in Texas in FY2023",
                               "Compare DWSRF and CWSRF obligations in FY2023", "DWSRF outlays in California in FY2023",
                               "DWSRF obligations in FY2007?", "Obligations for Assistance Listing 20.507 in FY2023?"])
def test_narrower_or_unrepresentable_questions_never_reach_the_tools(live_client, q):
    c, h = live_client
    rep = ask(c, h, q, use_model=False)
    assert rep["status"] in ("unsupported", "needs_clarification")
    assert not tool_calls(rep) and not rep.get("observations") and rep.get("answer") is None
    assert no_figures(rep.get("unsupported_reason")) and no_figures(rep.get("clarification_question"))


def test_the_current_fiscal_year_is_declined_as_incomplete(live_client):
    c, h = live_client
    fy = assistant.last_complete_fy() + 1
    rep = ask(c, h, f"DWSRF obligations in FY{fy}?", use_model=False)
    assert rep["status"] == "unsupported" and "has not ended" in rep["unsupported_reason"] and not tool_calls(rep)


def test_a_question_needing_more_requests_than_the_limit_is_declined_up_front(live_client):
    c, h = live_client
    rep = ask(c, h, "DWSRF obligations in California, Texas, Ohio and Florida in FY2022 and FY2023", use_model=False)
    assert rep["status"] == "unsupported" and "8 USAspending requests" in rep["unsupported_reason"]
    assert not tool_calls(rep)


def test_a_model_plan_naming_the_wrong_program_is_never_fetched(make_client):
    c = make_client(live=True, scripts=[[interp(topic="dwsrf", fiscal_years=[2023])]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, CWSRF_Q)
    check = next(t for t in rep["trace"] if t["step"] == "check_plan")
    assert any(x.startswith("program:") for x in check["conflicts"])
    assert rep["status"] == "needs_clarification" and not tool_calls(rep)


# ---------------------------------------------------------------- failures never give part of an answer

class FailsOn:
    """Recorded responses, except that requests for one state fail."""

    def __init__(self, state):
        self.inner, self.state = RecordedTransport(FIXTURES), state

    def post_json(self, url, body, timeout):
        if any(loc["state"] == self.state for loc in body["filters"].get("recipient_locations", [])):
            raise ToolError("USAspending could not be reached (TimeoutError)")
        return self.inner.post_json(url, body, timeout)


def test_one_failed_request_withholds_the_whole_comparison(make_client):
    c = make_client(live=True, transport=FailsOn("TX"))
    h = login(c)
    rep = ask(c, h, ADAM_Q, use_model=False)
    assert rep["report_kind"] == "live" and rep["status"] == "unsupported"
    assert rep["observations"] == [] and rep["chart"] is None and rep["citations"] == []
    assert "Texas" in rep["unsupported_reason"] and no_figures(rep["unsupported_reason"])
    assert [("error" in t["result"]) for t in tool_calls(rep)] == [False, True]
    assert "313,116,922" not in json.dumps(rep)
    assert c.get(f"/api/reports/{rep['report_id']}/citations/C1", headers=h).status_code == 404
    assert c.get(f"/api/reports/{rep['report_id']}", headers=h).json()["status"] == "unsupported"


def test_an_unrecorded_state_is_declined_offline(live_client):
    c, h = live_client
    rep = ask(c, h, "DWSRF obligations in New York in FY2023?", use_model=False)
    assert rep["report_kind"] == "live" and rep["status"] == "unsupported" and rep["observations"] == []


# ---------------------------------------------------------------- the kill switch

def test_with_live_sources_off_only_the_extract_answers(make_client):
    c = make_client(live=False)
    h = login(c)
    for q in (CWSRF_Q, "what were dwsrf obligations in ca in fy2023?"):
        rep = ask(c, h, q, use_model=False)
        assert rep["status"] == "unsupported" and not tool_calls(rep)
    assert c.get("/api/topic").json()["live_sources"]["enabled"] is False


def test_live_sources_off_from_the_environment(monkeypatch):
    monkeypatch.setenv("LIVE_SOURCES", "off")
    assert Settings.from_env().live_sources is False
    monkeypatch.setenv("LIVE_SOURCES", "on")
    assert Settings.from_env().live_sources is True


def test_topic_lists_what_live_sources_cover(live_client):
    c, _ = live_client
    info = c.get("/api/topic").json()["live_sources"]
    assert info["enabled"] is True and info["programs"]["66.458"].startswith("Clean Water")
    assert info["first_fiscal_year"] == 2008 and info["last_fiscal_year"] == assistant.last_complete_fy()
    assert info["max_requests_per_question"] == 6


def test_the_year_clarification_names_the_live_years(live_client):
    c, h = live_client
    rep = ask(c, h, "How much did the DWSRF obligate?", use_model=False)
    assert rep["status"] == "needs_clarification"
    assert f"FY2008 to FY{assistant.last_complete_fy()}" in rep["clarification_question"]
    assert "extract" not in rep["clarification_question"]


# ---------------------------------------------------------------- Astra step 3 review

def recorder_client(make_client, script=None):
    t = RecordedTransport(FIXTURES)
    c = make_client(live=True, transport=t, scripts=[script] if script else None)
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    return c, h, t


def sent(t):
    """The outgoing request bodies, as (recipient states, fiscal year)."""
    return [([x["state"] for x in b["filters"].get("recipient_locations", [])], b["filters"]["time_period"][0]["end_date"][:4])
            for b in (call["body"] for call in t.calls)]


def timeout(_messages):
    raise TimeoutError("simulated model timeout")


@pytest.mark.parametrize("q", ["Compare DWSRF obligations in ca vs tx in FY2023", "Compare DWSRF obligations in CA vs TX in FY2023",
                               "Compare DWSRF obligations in ca versus tx in FY2023", "DWSRF obligations in ca vs. tx in fy2023"])
def test_a_comparison_keeps_both_places_after_a_timeout(make_client, q):
    """Finding 1: lowercase "vs" lost Texas and answered California alone."""
    c, h, t = recorder_client(make_client, [timeout])
    rep = ask(c, h, q)
    assert rep["mode"] == "offline" and rep["request_plan"]["operation"] == "compare_places"
    assert sent(t) == [(["CA"], "2023"), (["TX"], "2023")]
    assert rep["comparison"]["direction"] == "higher"


@pytest.mark.parametrize("q", ["Compare DWSRF obligations in California in FY2023", "Did DWSRF obligations increase in FY2023?",
                               "DWSRF obligations in Texas combined in FY2023"])
def test_an_incomplete_comparison_asks_for_both_sides(make_client, q):
    c, h, t = recorder_client(make_client)
    rep = ask(c, h, q, use_model=False)
    assert rep["status"] == "needs_clarification" and t.calls == []
    assert rep["clarification_question"].endswith("?")


@pytest.mark.parametrize("q", ["Navajo Nation DWSRF obligations FY2023?", "What were the DWSRF obligations FY2023 first half?"])
@pytest.mark.parametrize("live", [True, False])
def test_unrecognised_words_anywhere_never_get_a_total(make_client, q, live):
    """Finding 2: a qualifier before the program, or after the year, produced the national total."""
    c = make_client(live=live, scripts=[[timeout]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q)
    assert rep["mode"] == "offline" and rep["status"] == "unsupported" and rep["answer"] is None
    assert not tool_calls(rep) and no_figures(rep["unsupported_reason"])


def test_paired_places_and_years_are_not_expanded(make_client):
    """Finding 4, and re-review finding 2: declined (not clarified), and the next question starts fresh."""
    c, h, t = recorder_client(make_client)
    rep = ask(c, h, "DWSRF obligations in California in FY2022 and Texas in FY2023", use_model=False)
    assert rep["status"] == "unsupported" and t.calls == [] and "separate question" in rep["unsupported_reason"]
    nxt = ask(c, h, "DWSRF obligations in California in FY2023", use_model=False, follow_up_to=rep["report_id"])
    assert nxt["status"] == "answered" and sent(t) == [(["CA"], "2023")]
    assert nxt["observations"][0]["amount"] == "313116922.00"


def test_every_place_for_every_year_is_expanded_only_when_asked(make_client):
    c, h, t = recorder_client(make_client)
    rep = ask(c, h, "DWSRF obligations in California and Texas in FY2022 and FY2023", use_model=False)
    cells = [(s["geography"]["states"], s["period"]["fiscal_year"]) for s in rep["request_plan"]["required_scopes"]]
    assert cells == [(["CA"], 2022), (["CA"], 2023), (["TX"], 2022), (["TX"], 2023)]
    assert sent(t) == [(["CA"], "2022")]  # not recorded, so the run stops at the first request, with no figures
    assert rep["status"] == "unsupported" and rep["observations"] == []


def test_the_lovable_example_trace_is_what_a_model_run_records(make_client):
    """Astra step 3 review: the doc credited the model with the live tool calls. One model call; code fetches,
    through our MCP server (the default path, here in-process with recorded responses)."""
    from govtools.mcp_client import McpTools
    from govtools.mcp_server import build_server
    from govtools.tools import DirectTools, FallbackTools
    tools = FallbackTools(McpTools(build_server(RecordedTransport(FIXTURES))), DirectTools(RecordedTransport(FIXTURES)))
    c = make_client(live=True, tools=tools, scripts=[[interp(states=["CA", "TX"], fiscal_years=[2023],
                                                             operation="compare_places", geography_basis="recipient_location")]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, ADAM_Q)
    doc = doc_example(1)
    ours = [dict(x, interpretation="...") if "interpretation" in x else x for x in rep["trace"]]
    assert ours == doc["trace"] and rep["model_calls"] == doc["model_calls"] == 1
    assert rep["mode"] == doc["mode"] == "model"
    assert set(rep) == set(doc)  # the example shows every field the API returns, and no other


# ---------------------------------------------------------------- Astra step 3 re-review

@pytest.mark.parametrize("q", ["CA DWSRF OBLIGATIONS IN FY2023?", "DWSRF obligations FY2023, ca",
                               "DWSRF obligations for FY2023 in ca"])
def test_a_postal_code_anywhere_is_the_state_never_the_national_total(make_client, q):
    """Re-review finding 1: the only acceptable California answer is the state amount."""
    c, h, t = recorder_client(make_client, [timeout])
    rep = ask(c, h, q)
    assert rep["mode"] == "offline" and rep["status"] == "answered" and sent(t) == [(["CA"], "2023")]
    assert [o["amount"] for o in rep["observations"]] == ["313116922.00"]


def test_a_spaced_quarter_is_declined(make_client):
    c, h, t = recorder_client(make_client, [timeout])
    rep = ask(c, h, "DWSRF obligations FY2023 Q 1")
    assert rep["status"] == "unsupported" and "Q1" in rep["unsupported_reason"] and t.calls == [] and rep["answer"] is None


@pytest.mark.parametrize("q", ["Navajo Nation DWSRF obligations FY2023?", "What were the DWSRF obligations FY2023 first half?"])
def test_a_model_plan_that_omits_a_qualifier_gets_no_total(make_client, q):
    """Re-review finding 1: the whole-question check runs in model mode too."""
    from tests.conftest import final, tool_call
    c, h, t = recorder_client(make_client, [interp(fiscal_years=[2023]), tool_call(years=[2023]), final("DONE")])
    rep = ask(c, h, q)
    assert rep["mode"] == "model" and rep["status"] == "unsupported" and rep["answer"] is None
    assert not tool_calls(rep) and t.calls == [] and no_figures(rep["unsupported_reason"])
    check = next(x for x in rep["trace"] if x["step"] == "check_plan")
    assert "restriction: other" in check["added_from_question"]


def test_a_reply_naming_the_state_resolves_an_ambiguous_place(make_client):
    c, h, t = recorder_client(make_client)
    first = ask(c, h, "DWSRF obligations in me in FY2023?", use_model=False)
    assert first["status"] == "needs_clarification" and t.calls == []
    ask(c, h, "Maine", use_model=False, follow_up_to=first["report_id"])
    assert sent(t) == [(["ME"], "2023")]  # asked once, for Maine; not recorded, so no figures offline


class OffByOneDollar:
    """Recorded responses, with the Texas total changed by $1 so its cross-check fails."""

    def __init__(self):
        self.inner = RecordedTransport(FIXTURES)

    def post_json(self, url, body, timeout):
        raw, at = self.inner.post_json(url, body, timeout)
        return raw.replace(b"477261000.0", b"477261001.0"), at


def test_a_failed_cross_check_shows_no_remaining_figure(make_client):
    c = make_client(live=True, transport=OffByOneDollar())
    h = login(c)
    rep = ask(c, h, ADAM_Q, use_model=False)
    assert rep["status"] == "unsupported" and rep["chart"] is None and rep["comparison"] is None
    assert [o["check"]["status"] for o in rep["observations"]] == ["matched", "mismatch"]
    assert no_figures(rep["unsupported_reason"])


# ---------------------------------------------------------------- guide review (2026-12-17)

def guide_text() -> str:
    from tests.test_live_reports import ROOT
    return " ".join((ROOT / "docs" / "API_FOR_LOVABLE.md").read_text(encoding="utf-8").split())


def test_the_extract_example_shows_every_field_the_api_returns(live_client):
    from tests.test_live_reports import ROOT
    c, h = live_client
    rep = ask(c, h, "How much did the federal government obligate for the Drinking Water State Revolving Fund in "
              "FY2022 and FY2023?", use_model=False)
    text = (ROOT / "docs" / "API_FOR_LOVABLE.md").read_text(encoding="utf-8")
    section = text.split("## One working example: an extract report")[1].split("\n## ")[0]
    block = next(b for b in re.findall(r"```http\n(.*?)```", section, re.S) if b.startswith("POST /api/ask"))
    doc = json.loads(block[block.index("\n200\n{") + 5:])
    assert rep["report_kind"] == doc["report_kind"] == "extract"
    assert set(rep) == set(doc)
    assert rep["answer"] == doc["answer"] and rep["chart"] == doc["chart"]


def test_every_report_has_the_fields_the_guide_lists(make_client, live_client):
    c, h = live_client
    guide = guide_text()
    listed = re.findall(r"`(\w+)`", guide.split("Fields every new report from `POST /api/ask` has:")[1].split(". ")[0])
    assert "report_kind" in listed and "chart" in listed and len(listed) == 16
    failing = make_client(live=True, transport=FailsOn("TX"))
    fh = login(failing)
    reports = [ask(c, h, "How much did the federal government obligate for the Drinking Water State Revolving Fund "
                   "in FY2022 and FY2023?", use_model=False),     # extract, answered
               ask(c, h, "How much did we spend on drinking water in 2022?", use_model=False),  # needs clarification
               ask(c, h, "Write me a poem"),                       # topic gate
               ask(c, h, ADAM_Q, use_model=False),                 # live, answered
               ask(failing, fh, ADAM_Q, use_model=False)]          # live, a request failed
    assert [r["report_kind"] for r in reports] == ["extract", "extract", "extract", "live", "live"]
    for r in reports:
        assert set(listed) <= set(r), set(listed) - set(r)
    # The chart rule: draw only a non-null chart with bars.
    assert [bool(r["chart"] and r["chart"]["bars"]) for r in reports] == [True, False, False, True, False]
    assert reports[1]["chart"] == {"type": "bar", "x_label": "Fiscal year", "y_label": "Obligations (USD)", "bars": []}
    assert reports[4]["chart"] is None
    # Astra guide review, finding 4: evidence_by is null when nothing was retrieved, absent in live reports.
    assert [r.get("evidence_by", "absent") for r in reports] == ["code", None, None, "absent", "absent"]
    assert reports[3]["model_calls"] == 0 and reports[3]["trace"][0]["by"] == "code"  # same question as example 1
    assert "`null` when nothing was retrieved" in guide
    assert ("With `use_model: false`, or whenever the offline interpreter answers, the same question has "
            "`model_calls: 0`") in guide


def test_the_guide_points_the_topic_card_at_live_sources_and_has_no_build_labels(live_client):
    c, _ = live_client
    topic = c.get("/api/topic").json()
    guide = guide_text()
    for key in ("programs", "first_fiscal_year", "last_fiscal_year", "enabled"):
        assert key in topic["live_sources"]
        assert f"`live_sources.{key}`" in guide or f"`{key}`" in guide
    assert set(topic) == {"name", "reference_question", "source", "live_sources", "guardrails"}
    assert '`GET /api/topic` → `{"name","reference_question","source":{...},"live_sources":{...},"guardrails":{...}}`' in guide
    assert "Branch on `report_kind` first." in guide
    assert "Draw a chart only when `chart` is non-null and `chart.bars` is non-empty." in guide
    for stale in ("branch `expand-capabilities`", "build step", "5–20 s"):
        assert stale not in guide, stale


def test_the_topic_card_never_calls_the_extract_verified(make_client, make_dataset, tmp_path):
    """Astra guide review, finding 1: the check can be missing or for another file; the card says "Local extract"."""
    from app import data
    guide = guide_text()
    assert "**\"Local extract\"**" in guide and "verified totals" not in guide and "verified extract" not in guide
    from tests.conftest import row
    datasets = {"missing check": data.load_dataset(data.EXTRACT, data.SOURCE, tmp_path / "no-check.json"),
                "check for another file": make_dataset([row("K1", "2022-03-01", "10.00"), row("K2", "2023-03-01", "20.00")])}
    for why, ds in datasets.items():
        c = make_client(dataset=ds)
        h = login(c)
        topic = c.get("/api/topic").json()
        assert topic["source"]["fiscal_years"] and topic["source"]["retrieved_at_utc"], why
        rep = ask(c, h, "What were DWSRF obligations nationwide in FY2022 and FY2023?", use_model=False)
        assert rep["status"] == "answered" and [y["verified"] for y in rep["years"]] == [False, False], why
    c = make_client()
    rep = ask(c, login(c), "What were DWSRF obligations nationwide in FY2022 and FY2023?", use_model=False)
    assert [y["verified"] for y in rep["years"]] == [True, True]  # the real check: per-year "Verified" applies


def test_in_replay_the_card_offers_only_recorded_questions(live_client):
    """Astra guide review, finding 2: with recorded responses, the offered questions answer and others decline."""
    c, h = live_client
    guide = guide_text()
    row = guide.split("| `enabled: true`, `replay: true` |")[1].split("|")[0]
    offered = re.findall(r'"([^"]+\?|[^"]+\.)"', row)
    assert len(offered) == 2 and "**recorded responses only**" in row
    for q in offered:
        rep = ask(c, h, q, use_model=False)
        assert rep["report_kind"] == "live" and rep["status"] == "answered", q
    assert ask(c, h, "DWSRF obligations in New York in FY2023?", use_model=False)["status"] == "unsupported"
    assert "| `enabled: true`, `replay: false` |" in guide and "| `enabled: false` |" in guide


def test_the_guide_reads_a_missing_report_kind_as_extract(make_client):
    """Astra guide review, finding 3: the fallback is given at the first branching instruction."""
    guide = guide_text()
    first = guide.split("**Branch on `report_kind` first.**")[1].split("Fields every")[0]
    assert '`report.report_kind ?? "extract"`' in first
    c = make_client()
    h = login(c)
    rep = ask(c, h, "How much did the federal government obligate for the Drinking Water State Revolving Fund in "
              "FY2022 and FY2023?", use_model=False)
    store = c.app.state.store
    body = store.get_report(rep["report_id"], "researcher_a")
    body.pop("report_kind")
    store.db.execute("UPDATE reports SET body=? WHERE id=?", (json.dumps(body), rep["report_id"]))
    old = c.get(f"/api/reports/{rep['report_id']}", headers=h).json()
    assert "report_kind" not in old and old.get("report_kind", "extract") == "extract" and old["years"]


# ---------------------------------------------------------------- compatible operations
#
# values, compare_years and compare_places fetch the same observations, so a disagreement between the
# model's operation and the question's reading among them is resolved, recorded in the trace, and
# answered. Combined versus separate figures fetches different data, so that disagreement still asks.

REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"
TWO_STATES = "What were DWSRF obligations to recipients in California and Texas in FY2023?"
COMBINED_Q = "What were DWSRF obligations to recipients in California and Texas combined in FY2023?"
SAME_KEYS = ("answer", "request_plan", "observations", "comparison", "chart")


def check_step(rep):
    return next(x for x in rep["trace"] if x["step"] == "check_plan")


def places_plan(op, **kw):
    return interp(**{"states": ["CA", "TX"], "fiscal_years": [2023], "operation": op,
                     "geography_basis": "recipient_location", **kw})


@pytest.mark.parametrize("q", [REF_Q, "What were DWSRF obligations in FY2022 and FY2023?",
                               "How much did the DWSRF obligate in fiscal years 2022 and 2023?"])
@pytest.mark.parametrize("op", ["values", "compare_years"])
def test_two_years_are_answered_whichever_operation_the_model_reads(make_client, q, op):
    c, h, t = recorder_client(make_client, [interp(operation=op), tool_call(), final(GOOD_TEXT)])
    rep = ask(c, h, q)
    offline = ask(c, h, q, use_model=False)
    step = check_step(rep)
    assert rep["status"] == offline["status"] == "answered" and rep["model_calls"] >= 1 and offline["model_calls"] == 0
    assert step["conflicts"] == []
    assert any(x.startswith("operation:") for x in step["added_from_question"]) == (op != "compare_years")
    assert rep["answer"] == offline["answer"] and rep["years"] == offline["years"] and t.calls == []
    assert [y["fiscal_year"] for y in rep["years"]] == [2022, 2023]


@pytest.mark.parametrize("q", [ADAM_Q, TWO_STATES, "DWSRF obligations to recipients in CA and TX in FY2023"])
@pytest.mark.parametrize("op", ["values", "compare_places"])
def test_two_states_are_fetched_separately_whichever_operation_the_model_reads(make_client, q, op):
    c, h, t = recorder_client(make_client, [places_plan(op)])
    rep = ask(c, h, q)
    assert rep["status"] == "answered" and check_step(rep)["conflicts"] == []
    assert any(x.startswith("operation:") for x in check_step(rep)["added_from_question"]) == (op == "values")
    assert sent(t) == [(["CA"], "2023"), (["TX"], "2023")]
    assert rep["request_plan"]["operation"] == "compare_places" and rep["comparison"]["direction"] == "higher"
    offline = ask(c, h, q, use_model=False)
    for key in SAME_KEYS:
        assert rep[key] == offline[key], key


def test_an_explicit_combined_total_is_one_request_in_both_modes(make_client):
    c, h, t = recorder_client(make_client, [places_plan("combined")])
    rep = ask(c, h, COMBINED_Q)
    assert rep["status"] == "answered" and check_step(rep)["conflicts"] == []
    assert sent(t) == [(["CA", "TX"], "2023")] and len(rep["observations"]) == 1
    offline = ask(c, h, COMBINED_Q, use_model=False)
    for key in SAME_KEYS:
        assert rep[key] == offline[key], key


@pytest.mark.parametrize("q, op", [(COMBINED_Q, "compare_places"), (COMBINED_Q, "values"),
                                   (TWO_STATES, "combined"), (ADAM_Q, "combined")])
def test_combined_versus_separate_figures_is_never_resolved_silently(make_client, q, op):
    c, h, t = recorder_client(make_client, [places_plan(op)])
    rep = ask(c, h, q)
    assert any(x.startswith("operation:") for x in check_step(rep)["conflicts"])
    assert rep["status"] == "needs_clarification" and t.calls == []


@pytest.mark.parametrize("q, plan", [
    (ADAM_Q, places_plan("values", fiscal_years=[2022, 2023])),           # a year the question does not name
    (ADAM_Q, places_plan("compare_places", states=["CA", "TX", "NY"])),  # a state the question does not name
    (ADAM_Q, places_plan("values", topic="cwsrf")),                       # another program
    (ADAM_Q, places_plan("values", geography_basis="place_of_performance")),
    (REF_Q, interp(operation="compare_years", fiscal_years=[2021, 2023])),
    ("What were DWSRF outlays in FY2022 and FY2023?", interp(operation="compare_years")),
])
def test_genuine_scope_conflicts_still_stop_the_answer(make_client, q, plan):
    c, h, t = recorder_client(make_client, [plan])
    rep = ask(c, h, q)
    assert rep["status"] in ("needs_clarification", "unsupported") and rep["answer"] is None and t.calls == []
    assert [x for x in check_step(rep)["conflicts"] if not x.startswith("operation:")]


ONE_SIDED = [
    ("Were DWSRF obligations higher in FY2023?", interp(operation="compare_years", fiscal_years=[2023])),
    ("Were DWSRF obligations higher in California in FY2023?",
     interp(operation="compare_places", states=["CA"], fiscal_years=[2023])),
    ("Why were DWSRF obligations lower in FY2023?",
     interp(operation="compare_years", fiscal_years=[2023], request_type="why")),
]


@pytest.mark.parametrize("q, plan", ONE_SIDED)
@pytest.mark.parametrize("use_model", [True, False])
def test_a_comparison_with_one_side_asks_for_the_other_before_anything_is_fetched(make_client, q, plan, use_model):
    c, h, t = recorder_client(make_client, [plan])
    rep = ask(c, h, q, use_model=use_model)
    assert rep["status"] == "needs_clarification" and rep["answer"] is None and t.calls == []
    assert rep["clarification_question"].startswith("A comparison needs both sides")
    assert not tool_calls(rep) and "explanation" not in rep and no_figures(rep["clarification_question"])
    assert not [x for x in rep["trace"] if x.get("step") == "check_plan" and
                any("same figures" in a for a in x["added_from_question"])]


@pytest.mark.parametrize("use_model", [True, False])
def test_a_single_value_lookup_is_still_answered(make_client, use_model):
    c, h, t = recorder_client(make_client, [interp(fiscal_years=[2023])])
    rep = ask(c, h, "What were DWSRF obligations in FY2023?", use_model=use_model)
    assert rep["status"] == "answered" and [y["fiscal_year"] for y in rep["years"]] == [2023]


@pytest.mark.parametrize("model_states", [["TX", "CA"], ["TX"]])
def test_state_order_follows_the_question_not_the_model(make_client, model_states):
    c, h, t = recorder_client(make_client, [places_plan("compare_places", states=model_states)])
    rep = ask(c, h, TWO_STATES)
    offline = ask(c, h, TWO_STATES, use_model=False)
    assert rep["status"] == "answered" and rep["comparison"]["direction"] == "higher"
    for key in SAME_KEYS:
        assert rep[key] == offline[key], key
    strip = lambda cs: [{k: v for k, v in x.items() if k != "detail_path"} for x in cs]  # noqa: E731
    assert strip(rep["citations"]) == strip(offline["citations"])
