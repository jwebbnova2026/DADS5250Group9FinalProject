"""Live report contract (expansion plan build step 1): saved evidence, citations, report_kind.

The California and Texas evidence is real USAspending responses recorded on 2026-12-16
(tests/fixtures/usaspending). Responses built inside a test are marked synthetic and use
place-of-performance scopes, so they are never cross-checked against the extract.
"""

import json
import re
from pathlib import Path

from app import data
from app.live import (SPENDING_OVER_TIME, Evidence, Geography, Period, Program, RequestPlan, Scope,
                      build_live_report, spending_over_time_request)
from tests.conftest import login

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "usaspending"
DWSRF = Program(assistance_listings=["66.468"], name="Drinking Water State Revolving Fund (DWSRF)")
QUESTION = "Compare DWSRF obligations to recipients in California and Texas in FY2023."
RECORDED = {"ca": "2026-12-16T03:28:05Z", "tx": "2026-12-16T03:28:05Z", "ca_tx_combined": "2026-12-16T03:28:08Z"}


def scope(states, fy=2023, basis="recipient_location", quarter=None):
    return Scope(program=DWSRF, period=Period(fiscal_year=fy, quarter=quarter),
                 geography=Geography(basis=basis, states=list(states)))


def recorded(stem, cid):
    return Evidence(citation_id=cid, endpoint=SPENDING_OVER_TIME, method="POST",
                    request_body=json.loads((FIXTURES / f"sot_66468_fy2023_{stem}.request.json").read_text()),
                    retrieved_at_utc=RECORDED[stem],
                    response_bytes=(FIXTURES / f"sot_66468_fy2023_{stem}.response.json").read_bytes())


def synthetic(s: Scope, cid: str, amount: str | None) -> Evidence:
    """A made-up response for one scope. amount None means USAspending returned no row."""
    results = [] if amount is None else [{"aggregated_amount": json.loads(amount),
                                          "time_period": {"fiscal_year": str(s.period.fiscal_year)}}]
    body = json.dumps({"group": "fiscal_year", "results": results, "spending_level": "transactions",
                       "messages": ["synthetic test response"]}).encode()
    return Evidence(cid, SPENDING_OVER_TIME, "POST", spending_over_time_request(s), "2026-12-16T00:00:00Z", body)


def two_state_report(ds=None, tx="tx"):
    plan = RequestPlan(operation="compare_places", required_scopes=[scope(["CA"]), scope(["TX"])])
    ev = [(scope(["CA"]), recorded("ca", "C1")), (scope(["TX"]), tx if isinstance(tx, Evidence) else recorded(tx, "C2"))]
    return build_live_report(QUESTION, plan, ev, ds or data.default_dataset(), mode_note="test", model_calls=1)


def doc_example(n: int) -> dict:
    """The JSON response body of 'Example n' in the Lovable API doc."""
    text = (ROOT / "docs" / "API_FOR_LOVABLE.md").read_text(encoding="utf-8")
    section = text.split(f"### Example {n}:")[1].split("### Example")[0]
    block = re.search(r"```http\n(.*?)```", section, re.S).group(1)
    return json.loads(block[block.index("\n200\n{") + 5:])


def no_figures(text: str | None) -> bool:
    return text is None or ("$" not in text and not re.search(r"\d{1,3}(,\d{3})+|\d{5,}", text))


# ---------------------------------------------------------------- the example Adam builds against

def test_two_state_report_is_exactly_the_lovable_example():
    report, evidence = two_state_report()
    doc = doc_example(1)
    for key in ("report_kind", "question", "status", "answer", "unsupported_reason", "request_plan",
                "observations", "comparison", "chart", "tool_calls", "max_tool_calls", "model_calls", "replayed"):
        assert report[key] == doc[key], key
    for ours, theirs in zip(report["citations"], doc["citations"]):
        assert ours["text"] == theirs["text"] and ours["replayed"] == theirs["replayed"] is False
        assert ours["detail_path"].replace("{report_id}", doc["report_id"]) == theirs["detail_path"]
    assert [e.sha256 for e in evidence] == [
        "15507ca749e82e8f2f63aa3ec6353d4a3a9b7ea1271b812959bded5cb832b688",
        "4083af2537877a768d117fa1e0a55b865272f6f9b9f842bdcef6ec78f01cc2f7"]


def test_each_bar_resolves_through_its_observation_to_its_own_citation(make_client):
    c = make_client()
    h = login(c)
    report, evidence = two_state_report()
    rid = c.app.state.store.save_report("researcher_a", report, evidence)
    saved = c.get(f"/api/reports/{rid}", headers=h).json()
    obs = {o["observation_id"]: o for o in saved["observations"]}
    cites = {x["citation_id"]: x for x in saved["citations"]}
    seen = []
    for bar in saved["chart"]["bars"]:
        o = obs[bar["observation_id"]]
        assert bar["amount"] == o["amount"]
        detail = c.get(cites[o["citation_id"]]["detail_path"], headers=h).json()
        assert detail["observation_ids"] == [o["observation_id"]]
        assert detail["result_rows_used"][0]["aggregated_amount"] == o["amount"]
        seen.append(detail["request_body"]["filters"]["recipient_locations"][0]["state"])
    assert seen == ["CA", "TX"]
    doc = doc_example(3)
    detail = c.get(f"/api/reports/{rid}/citations/C1", headers=h).json()
    for key in doc:
        if key not in ("report_id", "response_messages"):  # the doc shortens USAspending's notices
            assert detail[key] == doc[key], key
    assert detail["replayed"] is False  # the doc shows a real retrieval, as does this evidence


# ---------------------------------------------------------------- reopening and ownership

def test_reopened_live_report_is_the_saved_report_and_private(make_client):
    c = make_client()
    a, b = login(c), login(c, "researcher_b")
    report, evidence = two_state_report()
    rid = c.app.state.store.save_report("researcher_a", report, evidence)
    reopened = c.get(f"/api/reports/{rid}", headers=a).json()
    assert reopened == report
    assert "source_current" not in reopened and "years" not in reopened
    assert c.get(f"/api/reports/{rid}/years/2023", headers=a).status_code == 404
    assert c.get(f"/api/reports/{rid}/citations/C9", headers=a).status_code == 404
    assert c.get(f"/api/reports/{rid}", headers=b).status_code == 404
    assert c.get(f"/api/reports/{rid}/citations/C1", headers=b).status_code == 404


def test_replacing_the_extract_leaves_a_live_report_unchanged(make_client, make_dataset):
    c = make_client()
    report, evidence = two_state_report()
    rid = c.app.state.store.save_report("researcher_a", report, evidence)
    from tests.conftest import row
    other = make_dataset([row("T1", "2022-11-01", "5.00")])
    c2 = make_client(dataset=other)  # same database file, different local CSV
    h = login(c2)
    assert c2.get(f"/api/reports/{rid}", headers=h).json() == report
    assert c2.get(f"/api/reports/{rid}/citations/C2", headers=h).json()["observations"][0]["amount"] == "477261000.00"


def test_old_reports_without_report_kind_behave_as_extract_reports(make_client):
    c = make_client()
    h = login(c)
    rep = c.post("/api/ask", headers=h, json={"question": "How much did the federal government obligate for the "
                 "Drinking Water State Revolving Fund in FY2022 and FY2023?", "use_model": False}).json()
    assert rep["report_kind"] == "extract"
    store = c.app.state.store
    body = store.get_report(rep["report_id"], "researcher_a")
    body.pop("report_kind")
    store.db.execute("UPDATE reports SET body=? WHERE id=?", (json.dumps(body), rep["report_id"]))
    old = c.get(f"/api/reports/{rep['report_id']}", headers=h).json()
    assert old["source_current"] is True and "report_kind" not in old
    assert c.get(old["citations"][0]["detail_path"], headers=h).json()["reconciles"] is True
    assert c.get(f"/api/reports/{rep['report_id']}/citations/1", headers=h).status_code == 404


# ---------------------------------------------------------------- withheld and incomplete evidence

def test_a_failed_cross_check_withholds_every_figure(make_client):
    tx = recorded("tx", "C2")
    tx.response_bytes = tx.response_bytes.replace(b"477261000.0", b"477261001.0")
    report, evidence = two_state_report(tx=tx)
    assert report["status"] == "unsupported"
    assert report["answer"] is None and report["chart"] is None and report["comparison"] is None
    assert no_figures(report["unsupported_reason"]) and "Texas" in report["unsupported_reason"]
    o2 = report["observations"][1]
    assert o2["amount"] is None and o2["check"]["status"] == "mismatch"
    assert o2["check"]["live_total"] == "477261001.00" and o2["check"]["compared_total"] == "477261000.00"
    c = make_client()
    h = login(c)
    rid = c.app.state.store.save_report("researcher_a", report, evidence)
    assert c.get(f"/api/reports/{rid}", headers=h).json() == report
    assert c.get(f"/api/reports/{rid}/citations/C2", headers=h).json()["check"]["status"] == "mismatch"


def test_a_duplicate_or_missing_state_blocks_the_comparison():
    plan = RequestPlan(operation="compare_places", required_scopes=[scope(["CA"]), scope(["TX"])])
    ds = data.default_dataset()
    duplicate = [(scope(["CA"]), recorded("ca", "C1")), (scope(["CA"]), recorded("ca", "C2"))]
    missing = [(scope(["CA"]), recorded("ca", "C1"))]
    for ev in (duplicate, missing):
        report, saved = build_live_report(QUESTION, plan, ev, ds)
        assert report["status"] == "unsupported" and report["chart"] is None and saved == []
        assert no_figures(report["unsupported_reason"])


def test_compare_and_combined_need_different_requests():
    ds = data.default_dataset()
    both = scope(["CA", "TX"])
    combined = RequestPlan(operation="combined", required_scopes=[both])
    report, _ = build_live_report("DWSRF obligations to recipients in California and Texas combined in FY2023?",
                                  combined, [(both, recorded("ca_tx_combined", "C1"))], ds)
    assert report["status"] == "answered"
    assert [o["amount"] for o in report["observations"]] == ["790377922.00"]
    assert len(report["chart"]["bars"]) == 1 and report["comparison"] is None
    assert report["observations"][0]["check"]["note"] == "Matches the dated extract's 27 California and Texas transactions to the cent."
    assert "to recipients in California and Texas combined" in report["answer"]
    # The combined response cannot stand in for two state figures, nor two state figures for a combined one.
    compare = RequestPlan(operation="compare_places", required_scopes=[scope(["CA"]), scope(["TX"])])
    assert build_live_report(QUESTION, compare, [(both, recorded("ca_tx_combined", "C1"))], ds)[0]["status"] == "unsupported"
    split = [(scope(["CA"]), recorded("ca", "C1")), (scope(["TX"]), recorded("tx", "C2"))]
    assert build_live_report(QUESTION, combined, split, ds)[0]["status"] == "unsupported"


def test_change_over_time_gives_a_percentage_only_from_a_positive_start():
    ds = data.default_dataset()
    a, b = scope(["ND"], 2022, "place_of_performance"), scope(["ND"], 2023, "place_of_performance")
    plan = RequestPlan(operation="compare_years", required_scopes=[a, b])
    cases = {("100.00", "150.00"): ("rose", "50.0"), ("0", "25.00"): ("rose", None),
             ("-1918805.00", "10.00"): ("rose", None), ("40.00", "10.00"): ("fell", "-75.0"),
             ("7.00", "7.00"): ("unchanged", "0.0")}
    for (start, end), (direction, pct) in cases.items():
        report, _ = build_live_report("ND change", plan, [(a, synthetic(a, "C1", start)), (b, synthetic(b, "C2", end))], ds)
        assert report["status"] == "answered", report["unsupported_reason"]
        assert report["comparison"]["direction"] == direction and report["comparison"]["percent_change"] == pct
        assert ("%" in report["answer"]) == (pct is not None and direction != "unchanged")
        assert "higher" not in report["answer"] and "lower" not in report["answer"]
        assert report["observations"][0]["check"]["status"] == "not_checked"
    # A real zero is a figure; a missing row is not.
    zero, _ = build_live_report("ND", plan, [(a, synthetic(a, "C1", "0")), (b, synthetic(b, "C2", "0"))], ds)
    assert [o["amount"] for o in zero["observations"]] == ["0.00", "0.00"]
    gone, _ = build_live_report("ND", plan, [(a, synthetic(a, "C1", None)), (b, synthetic(b, "C2", "5.00"))], ds)
    assert gone["status"] == "unsupported" and no_figures(gone["unsupported_reason"])


def test_scopes_this_version_cannot_fetch_are_declined_not_broadened():
    ds = data.default_dataset()
    q1 = scope(["CA"], quarter=1)
    report, _ = build_live_report("CA in Q1 FY2023", RequestPlan(operation="values", required_scopes=[q1]),
                                  [(q1, recorded("ca", "C1"))], ds)
    assert report["status"] == "unsupported" and "quarters" in report["unsupported_reason"]
    same = RequestPlan(operation="compare_places", required_scopes=[scope(["CA"]), scope(["CA"])])
    assert build_live_report(QUESTION, same, [], ds)[0]["status"] == "unsupported"


# ---------------------------------------------------------------- regressions from Astra's step 1 review

def test_concurrent_asks_each_save_one_complete_report(make_client):
    """Finding 1: one SQLite connection is shared by every request, so access must be serialised."""
    import threading
    c = make_client()
    h = login(c)
    q = ("How much did the federal government obligate for the Drinking Water State Revolving Fund "
         "in FY2022 and FY2023?")
    for _ in range(6):
        results, barrier = [], threading.Barrier(2)

        def ask():
            barrier.wait()
            results.append(c.post("/api/ask", headers=h, json={"question": q, "use_model": False}))

        threads = [threading.Thread(target=ask) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
        ids = {r.json()["report_id"] for r in results}
        assert len(ids) == 2
        for r in results:
            assert c.get(r.json()["citations"][0]["detail_path"], headers=h).json()["reconciles"] is True
    assert len(c.get("/api/reports", headers=h).json()["reports"]) == 12


def test_a_failed_evidence_insert_rolls_back_only_that_report_and_retry_links_work(make_client):
    """Findings 1 and 4: rollback is complete, and paths are written only after commit."""
    c = make_client()
    h = login(c)
    store = c.app.state.store
    report, evidence = two_state_report()
    broken = [evidence[0], Evidence(**{**evidence[1].__dict__, "citation_id": evidence[0].citation_id})]
    before = len(store.list_reports("researcher_a"))
    try:
        store.save_report("researcher_a", report, broken)
        raise AssertionError("duplicate evidence keys should fail")
    except Exception as e:  # sqlite3.IntegrityError
        assert "UNIQUE" in str(e)
    assert len(store.list_reports("researcher_a")) == before
    assert "report_id" not in report and all("{report_id}" in x["detail_path"] for x in report["citations"])
    rid = store.save_report("researcher_a", report, evidence)
    for x in report["citations"]:
        assert x["detail_path"].startswith(f"/api/reports/{rid}/")
        assert c.get(x["detail_path"], headers=h).status_code == 200


def test_duplicate_incoming_citation_ids_are_renumbered_once_per_report():
    """Finding 4: the builder assigns citation IDs, so two inputs both called C1 cannot collide."""
    plan = RequestPlan(operation="compare_places", required_scopes=[scope(["CA"]), scope(["TX"])])
    ev = [(scope(["CA"]), recorded("ca", "C1")), (scope(["TX"]), recorded("tx", "C1"))]
    report, saved = build_live_report(QUESTION, plan, ev, data.default_dataset())
    assert [x["citation_id"] for x in report["citations"]] == ["C1", "C2"] == [e.citation_id for e in saved]
    assert "[C1]" in report["answer"] and "[C2]" in report["answer"]


def test_a_list_of_values_labels_each_figure_with_its_own_scope():
    """Finding 2: `values` across years or programs must not reuse the first scope's labels."""
    ds = data.default_dataset()
    a, b = scope(["CA"], 2022, "place_of_performance"), scope(["CA"], 2023, "place_of_performance")
    report, _ = build_live_report("CA by year", RequestPlan(operation="values", required_scopes=[a, b]),
                                  [(a, synthetic(a, "C1", "10.00")), (b, synthetic(b, "C2", "20.00"))], ds)
    assert report["status"] == "answered" and report["comparison"] is None
    assert [x["label"] for x in report["chart"]["bars"]] == ["FY2022", "FY2023"]
    assert "FY2022" not in report["chart"]["x_label"]
    assert report["answer"].count("Drinking Water State Revolving Fund") == 2 and "They" not in report["answer"]
    # Two programs in one state and year: each sentence names its program; labels would be ambiguous.
    other = Program(assistance_listings=["66.458"], name="Clean Water State Revolving Fund (CWSRF)")  # known since step 3
    c = Scope(program=other, period=Period(fiscal_year=2023), geography=Geography(basis="place_of_performance", states=["CA"]))
    report, _ = build_live_report("two programs", RequestPlan(operation="values", required_scopes=[b, c]),
                                  [(b, synthetic(b, "C1", "20.00")), (c, synthetic(c, "C2", "30.00"))], ds)
    assert report["status"] == "answered" and report["chart"] is None
    assert "Clean Water State Revolving Fund" in report["answer"] and "They" not in report["answer"]


def test_metadata_that_does_not_match_the_scope_is_never_matched():
    """Finding 3: same dollars, wrong program name, grouping, level, endpoint or period: never accepted."""
    ds = data.default_dataset()
    plan = RequestPlan(operation="values", required_scopes=[scope(["CA"])])
    wrong_name = Scope(program=Program(assistance_listings=["66.468"], name="Clean Water State Revolving Fund"),
                       period=Period(fiscal_year=2023), geography=Geography(basis="recipient_location", states=["CA"]))
    r, _ = build_live_report("x", RequestPlan(operation="values", required_scopes=[wrong_name]),
                             [(wrong_name, recorded("ca", "C1"))], ds)
    assert r["status"] == "unsupported"
    for old, new in [(b'"group":"fiscal_year"', b'"group":"quarter"'),
                     (b'"spending_level":"transactions"', b'"spending_level":"awards"'),
                     (b'{"fiscal_year":"2023"}', b'{"fiscal_year":"2023","quarter":"1"}')]:
        ev = recorded("ca", "C1")
        assert old in ev.response_bytes
        ev.response_bytes = ev.response_bytes.replace(old, new)
        r, _ = build_live_report("x", plan, [(scope(["CA"]), ev)], ds)
        assert r["status"] == "unsupported", new
    for field, value in [("endpoint", "https://api.usaspending.gov/api/v2/search/spending_by_award/"), ("method", "GET")]:
        ev = recorded("ca", "C1")
        setattr(ev, field, value)
        assert build_live_report("x", plan, [(scope(["CA"]), ev)], ds)[0]["status"] == "unsupported"
    import pytest
    from pydantic import ValidationError
    for bad in ({"quarter": 0}, {"quarter": 5}, {"month": 13}, {"month": 0}):
        with pytest.raises(ValidationError):
            Period(fiscal_year=2023, **bad)


# ---------------------------------------------------------------- Astra step 1 re-review follow-ups

def test_state_codes_are_normalised_known_and_distinct():
    import pytest
    from pydantic import ValidationError
    assert Geography(basis="recipient_location", states=["ca", " tx"]).states == ["CA", "TX"]
    assert Geography(basis="recipient_location", states=["VI"]).states == ["VI"]
    for bad in (["ZZ"], ["CA", "ca"], []):
        with pytest.raises(ValidationError):
            Geography(basis="recipient_location", states=bad)
    with pytest.raises(ValidationError):
        Geography(basis="national", states=["CA"])
    # Lowercase "ca" is California: a synthetic zero no longer "matches" zero rows.
    lower = Scope(program=DWSRF, period=Period(fiscal_year=2023), geography=Geography(basis="recipient_location", states=["ca"]))
    report, _ = build_live_report("ca", RequestPlan(operation="values", required_scopes=[lower]),
                                  [(lower, synthetic(lower, "C1", "0"))], data.default_dataset())
    assert report["observations"][0]["check"]["status"] == "mismatch"
    assert report["observations"][0]["check"]["compared_rows"] == 21


def test_malformed_amounts_are_refused_and_real_zero_or_negative_kept():
    ds = data.default_dataset()
    s = scope(["CA"], 2023, "place_of_performance")
    plan = RequestPlan(operation="values", required_scopes=[s])
    for bad in ("true", '"abc"', '"313116922"', "[1]"):
        report, _ = build_live_report("x", plan, [(s, synthetic(s, "C1", bad))], ds)
        assert report["status"] == "unsupported" and "not a number" in report["unsupported_reason"], bad
    nan = synthetic(s, "C1", "0")
    nan.response_bytes = nan.response_bytes.replace(b'"aggregated_amount": 0', b'"aggregated_amount": NaN')
    assert build_live_report("x", plan, [(s, nan)], ds)[0]["status"] == "unsupported"
    for ok, shown in (("0", "0.00"), ("-5.25", "-5.25")):
        report, _ = build_live_report("x", plan, [(s, synthetic(s, "C1", ok))], ds)
        assert report["observations"][0]["amount"] == shown


def test_the_guide_badge_does_not_say_live_for_a_recording():
    """Step 4 review 3: `check.status` names the cross-check only; `replayed` alone says recording or not."""
    text = (ROOT / "docs" / "API_FOR_LOVABLE.md").read_text(encoding="utf-8")
    assert '| `not_checked` | "Not cross-checked" |' in text and "live, not cross-checked" not in text
    assert '"Saved USAspending response"' in text and "`replayed: null`" in text
