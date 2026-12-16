"""The backend test page renders and opens both report kinds (Astra step 3 review, finding 3).

The page's own JavaScript runs in Node against real API responses from the test client. Skipped
when Node is not installed; offline either way.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import login
from tests.test_live_api import CWSRF_Q, FailsOn, OffByOneDollar
from tests.test_live_reports import QUESTION as ADAM_Q

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")
REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"


def render(c, h, report: dict) -> dict:
    """Run the page against `report`, answering its fetches with the real API."""
    paths = [x["detail_path"] for x in report.get("citations", [])]
    responses = {}
    for p in paths:
        r = c.get(p, headers=h)
        responses[p] = {"status": r.status_code, "body": r.json()}
    for y in report.get("years", []):  # extract bars open /years/{fy}
        p = f"/api/reports/{report['report_id']}/years/{y['fiscal_year']}"
        r = c.get(p, headers=h)
        responses[p] = {"status": r.status_code, "body": r.json()}
    payload = {"html": (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8"),
               "report": report, "responses": responses}
    done = subprocess.run([NODE, str(ROOT / "tests" / "page_harness.js")], input=json.dumps(payload),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["error"] is None, out["error"]
    for text in [out["answer_html"]] + [k["detail_html"] for k in out["clicks"]]:
        assert "undefined" not in text and "NaN" not in text
    return out


def ask(c, h, q):
    return c.post("/api/ask", headers=h, json={"question": q, "use_model": False}).json()


def test_live_bars_and_citations_open_their_own_saved_requests(make_client):
    c = make_client(live=True)
    h = login(c)
    rep = ask(c, h, ADAM_Q)
    out = render(c, h, rep)
    by = {(k["attr"], k["value"]): k for k in out["clicks"]}
    assert set(by) == {("data-obs", "O1"), ("data-obs", "O2"), ("data-cite", "C1"), ("data-cite", "C2")}
    rid = rep["report_id"]
    assert by[("data-obs", "O1")]["fetched"] == [f"/api/reports/{rid}/citations/C1"]
    assert by[("data-obs", "O2")]["fetched"] == [f"/api/reports/{rid}/citations/C2"]
    assert "$313,116,922.00" in by[("data-obs", "O1")]["detail_html"] and "matched" in by[("data-obs", "O1")]["detail_html"]
    assert "$477,261,000.00" in by[("data-cite", "C2")]["detail_html"] and '&quot;TX&quot;' in by[("data-cite", "C2")]["detail_html"]


def test_the_second_program_opens_its_citation(make_client):
    c = make_client(live=True)
    h = login(c)
    rep = ask(c, h, CWSRF_Q)
    assert rep["status"] == "answered"
    out = render(c, h, rep)
    assert [k["value"] for k in out["clicks"]] == ["O1", "C1"]
    assert all("$2,619,834,180.00" in k["detail_html"] for k in out["clicks"])


def test_a_failed_live_report_shows_its_reason(make_client):
    c = make_client(live=True, transport=FailsOn("TX"))
    h = login(c)
    rep = ask(c, h, ADAM_Q)
    out = render(c, h, rep)
    assert rep["chart"] is None and "Cannot answer" in out["answer_html"] and out["clicks"] == []


def test_extract_reports_still_open_their_transactions(make_client):
    c = make_client(live=True)
    h = login(c)
    out = render(c, h, ask(c, h, REF_Q))
    fy = [k for k in out["clicks"] if k["attr"] == "data-fy"]
    assert sorted({k["value"] for k in fy}) == ["2022", "2023"]
    assert all("reconciles" in k["detail_html"] and "Verified" in k["detail_html"] for k in fy)


def test_a_failed_cross_check_page_prints_no_remaining_figure(make_client):
    """Re-review finding 3: the page said "no figures are shown" and then printed California's amount."""
    c = make_client(live=True, transport=OffByOneDollar())
    h = login(c)
    rep = ask(c, h, ADAM_Q)
    out = render(c, h, rep)
    assert "Cannot answer" in out["answer_html"] and "313,116,922" not in out["answer_html"]
    assert {k["value"] for k in out["clicks"]} == {"C1", "C2"}  # the evidence opens only on request
    assert "mismatch" in next(k for k in out["clicks"] if k["value"] == "C2")["detail_html"]


def test_extract_reports_count_their_tool_calls_from_the_trace(make_client):
    c = make_client(live=True)
    h = login(c)
    out = render(c, h, ask(c, h, REF_Q))
    assert "1 tool calls" in out["answer_html"]


def test_a_replayed_report_says_it_is_a_recording(make_client):
    """Step 4 re-review: recorded evidence is labelled on the answer and on the opened citation."""
    c = make_client(live=True)  # replays tests/fixtures/usaspending
    h = login(c)
    rep = ask(c, h, CWSRF_Q)
    assert rep["replayed"] is True
    out = render(c, h, rep)
    assert "Recorded USAspending response" in out["answer_html"]
    assert all("recorded USAspending response" in k["detail_html"] for k in out["clicks"])


def test_a_live_report_has_no_recording_label(make_client):
    from tests.test_mcp import Synthetic
    c = make_client(live=True, transport=Synthetic())
    h = login(c)
    rep = ask(c, h, "DWSRF obligations to recipients in California in FY2021")
    assert rep["status"] == "answered" and rep["replayed"] is False
    out = render(c, h, rep)
    assert "ecorded USAspending response" not in out["answer_html"] + "".join(k["detail_html"] for k in out["clicks"])


def older_saved_report(c):
    """A live report saved before the `replayed` flag existed (the flag is absent everywhere)."""
    from tests.test_live_reports import two_state_report
    report, evidence = two_state_report()
    report.pop("replayed")
    for cite in report["citations"]:
        cite.pop("replayed")
    rid = c.app.state.store.save_report("researcher_a", report, evidence)
    return c.get(f"/api/reports/{rid}", headers=login(c)).json()


def test_an_older_report_keeps_its_unknown_flag_and_neutral_wording(make_client):
    """Step 4 review 3: a missing flag stays unknown (null in the detail), never reads as a fresh retrieval."""
    c = make_client()
    h = login(c)
    rep = older_saved_report(c)
    assert "replayed" not in rep and all("replayed" not in x for x in rep["citations"])
    detail = c.get(f"/api/reports/{rep['report_id']}/citations/C1", headers=h).json()
    assert detail["replayed"] is None
    out = render(c, h, rep)
    texts = [out["answer_html"]] + [k["detail_html"] for k in out["clicks"]]
    assert "Saved USAspending response" in out["answer_html"]
    assert all("saved USAspending response" in t for t in texts[1:]) and len(texts) == 5
    assert not any("ecorded USAspending response" in t for t in texts)
