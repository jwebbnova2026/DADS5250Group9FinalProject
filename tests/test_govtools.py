"""govtools guardrails and the obligations tool (expansion plan section 7, build step 3). Offline."""

import http.server
import json
import threading

import pytest

from govtools.http import MAX_RESPONSE_BYTES, Fetcher, LiveTransport, RecordedTransport, ToolError
from govtools.scope import (KNOWN_PROGRAMS, SPENDING_OVER_TIME, Geography, NotRepresentable, Period, Program, Scope,
                            spending_over_time_request)
from govtools.usaspending import get_obligations
from tests.conftest import FIXTURES

CA_SHA = "15507ca749e82e8f2f63aa3ec6353d4a3a9b7ea1271b812959bded5cb832b688"
CWSRF_SHA = "0838b044e593fd6c33ea40af9e09b1604347d549018a6ec060e014254d38f77d"


def scope(listing="66.468", fy=2023, states=(), basis="recipient_location"):
    return Scope(program=Program(assistance_listings=[listing], name=KNOWN_PROGRAMS[listing]),
                 period=Period(fiscal_year=fy),
                 geography=Geography(basis=basis if states else "national", states=list(states)))


class Canned:
    """A transport that returns fixed bytes and counts calls."""

    def __init__(self, body: bytes):
        self.body, self.calls = body, 0

    def post_json(self, url, body, timeout):
        self.calls += 1
        return self.body, "2026-12-16T00:00:00Z"


def good_body(amount=1.0, fy="2023") -> bytes:
    return json.dumps({"group": "fiscal_year", "spending_level": "transactions",
                       "results": [{"aggregated_amount": amount, "time_period": {"fiscal_year": fy}}]}).encode()


# ---------------------------------------------------------------- recorded responses

def test_recorded_california_response_is_replayed_byte_for_byte():
    ev = get_obligations(scope(states=["CA"]), Fetcher(RecordedTransport(FIXTURES)), "C1")
    assert ev.sha256 == CA_SHA and ev.retrieved_at_utc == "2026-12-16T03:28:05Z"
    assert ev.request_body == json.loads((FIXTURES / "sot_66468_fy2023_ca.request.json").read_text())


def test_the_second_program_is_a_real_recording():
    """Build step 3: one recorded obligations request for a second program (the CWSRF, 66.458)."""
    ev = get_obligations(scope("66.458"), Fetcher(RecordedTransport(FIXTURES)), "C1")
    assert ev.sha256 == CWSRF_SHA
    assert ev.request_body == {"group": "fiscal_year", "filters": {"program_numbers": ["66.458"], "time_period": [
        {"start_date": "2022-10-01", "end_date": "2023-09-30"}]}}
    assert [str(r["aggregated_amount"]) for r in ev.response()["results"]] == ["2619834180.0"]


def test_an_unrecorded_request_is_refused_not_invented():
    with pytest.raises(ToolError, match="no recorded"):
        get_obligations(scope(states=["NY"]), Fetcher(RecordedTransport(FIXTURES)))


def test_every_fixture_is_indexed_and_carries_no_secret():
    from govtools.context import load_sources
    index = json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))
    stems = {r["stem"] for r in index["recordings"]}
    on_disk = {p.name.removesuffix(".response.json") for p in FIXTURES.glob("*.response.json")} | \
        {p.name.removesuffix(".response.html") for p in FIXTURES.glob("*.response.html")}
    assert stems == on_disk
    curated = {s.url for s in load_sources().values()}
    for r in index["recordings"]:
        if r.get("method") == "GET":  # a curated context page, recorded by scripts/record_context.py
            assert r["endpoint"] in curated and "?" not in r["endpoint"]
            continue
        assert r["endpoint"] == SPENDING_OVER_TIME
        text = (FIXTURES / f"{r['stem']}.request.json").read_text().lower()
        assert not any(word in text for word in ("key", "token", "password", "secret"))


# ---------------------------------------------------------------- guardrails

def test_only_allowlisted_endpoints_are_reached():
    t = Canned(good_body())
    for url in ("https://api.usaspending.gov/api/v2/search/spending_by_award/", "https://example.com/",
                "http://api.usaspending.gov/api/v2/search/spending_over_time/", "http://169.254.169.254/latest/"):
        with pytest.raises(ToolError, match="allowlist"):
            Fetcher(t).post(url, {})
    assert t.calls == 0


def test_an_oversized_response_is_refused():
    with pytest.raises(ToolError, match="larger than"):
        Fetcher(Canned(b" " * (MAX_RESPONSE_BYTES + 1))).post(SPENDING_OVER_TIME, {})


def test_a_repeated_request_is_served_from_the_cache():
    t = Canned(good_body())
    f = Fetcher(t)
    a = get_obligations(scope(), f)
    b = get_obligations(scope(), f)
    assert t.calls == 1 and a.response_bytes == b.response_bytes


@pytest.mark.parametrize("body,why", [
    (b"not json", "readable JSON"),
    (b"[1, 2]", "JSON object"),
    (json.dumps({"group": "month", "spending_level": "transactions", "results": []}).encode(), "fiscal year"),
    (json.dumps({"group": "fiscal_year", "spending_level": "awards", "results": []}).encode(), "transaction level"),
    (json.dumps({"group": "fiscal_year", "spending_level": "transactions",
                 "results": [{"aggregated_amount": "1", "time_period": {"fiscal_year": "2023"}}]}).encode(), "not a number"),
])
def test_a_malformed_response_is_refused(body, why):
    with pytest.raises(ToolError, match=why):
        get_obligations(scope(), Fetcher(Canned(body)))


def test_a_scope_the_tools_cannot_represent_is_refused_before_any_request():
    t = Canned(good_body())
    bad = Scope(program=Program(assistance_listings=["20.507"], name="Transit"), period=Period(fiscal_year=2023),
                geography=Geography(basis="national"))
    with pytest.raises(NotRepresentable):
        get_obligations(bad, Fetcher(t))
    with pytest.raises(NotRepresentable):
        spending_over_time_request(scope().model_copy(update={"period": Period(fiscal_year=2023, quarter=1)}))
    assert t.calls == 0


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.send_response(302)
        self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_a_redirect_is_refused():
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(ToolError, match="redirect"):
            LiveTransport().post_json(f"http://127.0.0.1:{server.server_port}/", {}, 5)
    finally:
        server.shutdown()


def test_an_unreachable_source_is_a_tool_error():
    with pytest.raises(ToolError, match="could not be reached"):
        LiveTransport().post_json("http://127.0.0.1:9/", {}, 2)  # port 9 (discard) is closed


@pytest.mark.live
def test_live_usaspending_still_returns_the_recorded_california_figure():
    """Real network (run with -m live; never in CI). USAspending revises records, so a change here is news, not a bug."""
    ev = get_obligations(scope(states=["CA"]), Fetcher(), "C1")
    rows = ev.response()["results"]
    assert [str(r["aggregated_amount"]) for r in rows] == ["313116922.0"]
