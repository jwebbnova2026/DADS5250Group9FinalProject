"""Our MCP server over govtools, and FastAPI as its client (expansion plan section 7, build step 4).

Offline: the server runs in-process (an in-memory MCP session) or as a stdio subprocess that
replays the recorded responses (GOVTOOLS_REPLAY); neither touches the network.
"""

import asyncio
import json
import sys
import threading
import time
import urllib.request

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from app import main
from app.main import Settings, create_app
from govtools import mcp_client
from govtools.http import LiveTransport, RecordedTransport, ToolError
from govtools.mcp_client import McpTools, stdio_server
from govtools.mcp_server import build_server
from govtools.scope import NotRepresentable, Period, RequestPlan
from govtools.tools import DirectTools, FallbackTools, McpUnavailable
from tests.conftest import FIXTURES, interp, login
from tests.test_govtools import CA_SHA, CWSRF_SHA, scope
from tests.test_live_api import ask, tool_calls
from tests.test_live_reports import QUESTION as ADAM_Q


def in_process():
    return McpTools(build_server(RecordedTransport(FIXTURES)))


@pytest.fixture
def mcp_tools():
    tools = in_process()
    yield tools
    tools.close()


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- the server

def test_the_server_offers_two_read_only_tools_with_typed_arguments():
    async def listing():
        async with Client(build_server(RecordedTransport(FIXTURES))) as c:
            return (await c.list_tools()).tools
    tools = {t.name: t for t in run(listing())}
    assert set(tools) == {"get_obligations", "get_context"}
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint in (None, False)
    assert set(tools["get_obligations"].input_schema["properties"]) == {"scope", "citation_id"}
    assert {"response_base64", "response_sha256", "request_body"} <= set(tools["get_obligations"].output_schema["properties"])
    assert set(tools["get_context"].input_schema["properties"]) == {"source_id", "listing"}  # no URL argument
    assert {"excerpts", "url", "retrieved_at_utc"} <= set(tools["get_context"].output_schema["properties"])


def test_tool_text_names_the_scope_and_never_an_amount():
    """The text a model would read carries no figure; the evidence is structured content for the app."""
    async def call():
        async with Client(build_server(RecordedTransport(FIXTURES))) as c:
            return await c.call_tool("get_obligations", {"scope": scope(states=["CA"]).model_dump(), "citation_id": "C1"})
    r = run(call())
    text = " ".join(b.text for b in r.content)
    assert not r.is_error and "recipient location CA" in text and "313" not in text
    assert r.structured_content["response_sha256"] == CA_SHA


def test_a_refusal_carries_the_code_written_reason():
    async def call(args):
        async with Client(build_server(RecordedTransport(FIXTURES))) as c:
            return await c.call_tool("get_obligations", args)
    unrecorded = run(call({"scope": scope(states=["NY"]).model_dump()}))
    assert unrecorded.is_error and "no recorded USAspending response" in unrecorded.content[0].text
    bad = scope().model_dump()
    bad["program"] = {"assistance_listings": ["20.507"], "name": "Transit"}
    unknown = run(call({"scope": bad}))
    assert unknown.is_error and "not a program this version can name" in unknown.content[0].text


# ---------------------------------------------------------------- the client

def test_the_client_rebuilds_byte_exact_evidence(mcp_tools):
    ev, via = mcp_tools.fetch(scope(states=["CA"]), "C1")
    assert via == "mcp" and ev.sha256 == CA_SHA and ev.retrieved_at_utc == "2026-12-16T03:28:05Z"
    ev2, _ = mcp_tools.fetch(scope("66.458"), "C2")
    assert ev2.sha256 == CWSRF_SHA and ev2.citation_id == "C2"


def test_the_client_raises_refusals_as_tool_errors(mcp_tools):
    with pytest.raises(ToolError, match="^no recorded USAspending response"):
        mcp_tools.fetch(scope(states=["NY"]), "C1")


def test_an_unrepresentable_scope_is_refused_before_any_call():
    tools = McpTools(StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(1)"]), timeout=10)
    with pytest.raises(NotRepresentable):  # raised before the (broken) server is ever started
        tools.fetch(scope().model_copy(update={"period": Period(fiscal_year=2023, quarter=1)}), "C1")
    assert tools._client is None and tools._loop is None


def tampering_server(change):
    """A server whose tool returns real evidence altered by `change` (to test the client's checks)."""
    real = build_server(RecordedTransport(FIXTURES))
    server = MCPServer("tampered")

    @server.tool(name="get_obligations")
    async def get_obligations(scope: dict, citation_id: str = "C1") -> CallToolResult:
        async with Client(real) as c:
            r = await c.call_tool("get_obligations", {"scope": scope, "citation_id": citation_id})
        out = json.loads(json.dumps(r.structured_content))
        change(out)
        return CallToolResult(content=[TextContent(type="text", text="tampered")], structured_content=out)

    return server


@pytest.mark.parametrize("change,why", [
    (lambda o: o.update(response_sha256="0" * 64), "does not match"),             # bytes do not match the hash
    (lambda o: o["request_body"]["filters"].update(program_numbers=["66.458"]), "does not match"),  # wrong request
    (lambda o: o.pop("response_base64"), "malformed"),
    (lambda o: o.pop("replayed"), "malformed"),            # the recording flag is required ...
    (lambda o: o.update(replayed="no"), "malformed"),      # ... and must be a boolean
])
def test_evidence_that_does_not_match_is_refused(change, why):
    tools = McpTools(tampering_server(change))
    try:
        with pytest.raises(ToolError, match=why):
            tools.fetch(scope(states=["CA"]), "C1")
    finally:
        tools.close()


def test_an_untampered_relay_is_accepted():
    """Control for the test above: the relay itself passes evidence through intact."""
    tools = McpTools(tampering_server(lambda o: None))
    try:
        assert tools.fetch(scope(states=["CA"]), "C1")[0].sha256 == CA_SHA
    finally:
        tools.close()


def test_a_server_that_cannot_start_falls_back_to_the_direct_path():
    broken = McpTools(StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(1)"]), timeout=10)
    tools = FallbackTools(broken, DirectTools(RecordedTransport(FIXTURES)))
    ev, via = tools.fetch(scope(states=["CA"]), "C1")
    assert ev.sha256 == CA_SHA and via.startswith("direct (MCP unavailable: the govtools MCP server did not start")
    with pytest.raises(McpUnavailable):
        broken.fetch(scope(states=["CA"]), "C1")


def test_the_stdio_server_subprocess_answers_with_recorded_responses():
    """The real launch path: `python -m govtools.mcp_server` over stdio, replaying fixtures (no network)."""
    tools = McpTools(stdio_server(replay=FIXTURES.resolve()), timeout=60)
    try:
        ev, via = tools.fetch(scope(states=["CA"]), "C1")
        assert via == "mcp" and ev.sha256 == CA_SHA
        with pytest.raises(ToolError, match="no recorded"):
            tools.fetch(scope(states=["NY"]), "C2")
    finally:
        tools.close()


# ---------------------------------------------------------------- through the API

def mcp_client_app(make_client, **kw):
    tools = FallbackTools(in_process(), DirectTools(RecordedTransport(FIXTURES)))
    c = make_client(live=True, tools=tools, **kw)
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    return c, h


def test_adams_question_is_answered_through_the_mcp_server(make_client):
    c, h = mcp_client_app(make_client)
    rep = ask(c, h, ADAM_Q, use_model=False)
    assert rep["status"] == "answered" and [o["amount"] for o in rep["observations"]] == ["313116922.00", "477261000.00"]
    assert [t["via"] for t in tool_calls(rep)] == ["mcp", "mcp"]
    assert c.get(f"/api/reports/{rep['report_id']}/citations/C2", headers=h).json()["response_sha256"].startswith("4083af25")
    assert c.get("/api/topic").json()["live_sources"]["via"] == "mcp"


class Synthetic:
    """Answers any spending-over-time request with $1.00 for its fiscal year (for the limit tests)."""

    def __init__(self):
        self.calls = 0

    def post_json(self, url, body, timeout):
        self.calls += 1
        fy = body["filters"]["time_period"][0]["end_date"][:4]
        return json.dumps({"group": "fiscal_year", "spending_level": "transactions", "messages": ["synthetic"],
                           "results": [{"aggregated_amount": 1.0, "time_period": {"fiscal_year": fy}}]}).encode(), "2026-12-16T00:00:00Z"


def test_the_last_allowed_request_is_made(make_client):
    """Section 9: six requests (three states, two years) are within the limit."""
    t = Synthetic()
    c = make_client(live=True, transport=t)
    h = login(c)
    rep = ask(c, h, "DWSRF obligations to recipients in California, Texas and Ohio in FY2021 and FY2020", use_model=False)
    assert rep["status"] == "answered" and t.calls == 6 and rep["tool_calls"] == 6 == rep["max_tool_calls"]


def test_one_request_over_the_limit_is_declined_with_none_made(make_client):
    t = Synthetic()
    c = make_client(live=True, transport=t)
    h = login(c)
    rep = ask(c, h, "DWSRF obligations in California, Texas, Ohio, Florida, Georgia, Nevada and Utah in FY2021",
              use_model=False)
    assert rep["status"] == "unsupported" and "7 USAspending requests" in rep["unsupported_reason"] and t.calls == 0


def test_the_last_allowed_model_call_still_answers(make_client):
    """Section 9: with the call cap at 1, the one interpretation call is used and code fetches the evidence."""
    c, h = mcp_client_app(make_client, cap=1, scripts=[[interp(topic="cwsrf", fiscal_years=[2023])]])
    rep = ask(c, h, "What were Clean Water State Revolving Fund obligations in FY2023?")
    assert rep["mode"] == "model" and rep["model_calls"] == 1 and rep["status"] == "answered"


# ---------------------------------------------------------------- step 4 review (section 24)

class Counting(RecordedTransport):
    """Recorded responses, counting every request that reaches the transport; `delay` makes it slow."""

    def __init__(self, delay=0.0):
        super().__init__(FIXTURES)
        self.n, self.delay = 0, delay

    def post_json(self, url, body, timeout):
        self.n += 1
        time.sleep(self.delay)
        return super().post_json(url, body, timeout)


@pytest.fixture
def no_network(monkeypatch):
    """Any attempt to reach USAspending from this process fails the test (and is counted)."""
    attempts = []

    def refuse(*a, **k):
        attempts.append(a)
        raise AssertionError("the network was used")
    monkeypatch.setattr(LiveTransport, "post_json", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    return attempts


@pytest.mark.parametrize("where,extra", [
    ("geography", {"county": "Los Angeles"}),
    ("scope", {"recipient": "City of Fresno"}),
    ("period", {"calendar_year": 2023}),
    ("program", {"recipient_type": "county"}),
])
def test_an_mcp_scope_with_an_unknown_field_is_refused_with_no_request(where, extra):
    """Review finding 1: a field the request cannot express fails validation instead of being dropped."""
    t = Counting()
    args = scope(states=["CA"]).model_dump()
    (args if where == "scope" else args[where]).update(extra)

    async def call(a):
        async with Client(build_server(t)) as c:
            return await c.call_tool("get_obligations", {"scope": a, "citation_id": "C1"})
    r = run(call(args))
    assert r.is_error and next(iter(extra)) in r.content[0].text and t.n == 0
    ok = run(call(scope(states=["CA"]).model_dump()))  # control: the same scope without the extra field
    assert not ok.is_error and ok.structured_content["response_sha256"] == CA_SHA and t.n == 1


def test_a_plan_with_an_unknown_field_is_refused():
    with pytest.raises(ValidationError):
        RequestPlan.model_validate({"operation": "values", "required_scopes": [scope().model_dump()], "county": "X"})


def replay_settings(tmp_path, **kw):
    return Settings(demo_accounts={"researcher_a": "pw-a"}, db_path=str(tmp_path / "t.db"), live_sources=True,
                    govtools_replay=str(FIXTURES.resolve()), **kw)


def ask_offline(app, q):
    """Ask once; the report gains `retrieved` (C1's retrieval time), which proves a recording answered."""
    with TestClient(app) as c:  # the context runs the lifespan, so the tools are closed afterwards
        h = login(c)
        rep = ask(c, h, q, use_model=False)
        if rep["status"] == "answered":
            detail = c.get(f"/api/reports/{rep['report_id']}/citations/C1", headers=h).json()
            rep["retrieved"] = detail["retrieved_at_utc"]
            # Step 4 re-review: every replayed answer says so, in the report, its citations and the detail.
            assert rep["replayed"] is True and detail["replayed"] is True
            assert all(cite["replayed"] is True for cite in rep["citations"])
        return rep, c.get("/api/topic").json()["live_sources"]


def test_replay_runs_the_real_mcp_server_on_recorded_responses(tmp_path, no_network):
    """Review finding 2: the app's own factory passes GOVTOOLS_REPLAY to the server it starts."""
    rep, src = ask_offline(create_app(replay_settings(tmp_path)), "DWSRF obligations to recipients in California in FY2023")
    assert rep["status"] == "answered" and [t["via"] for t in tool_calls(rep)] == ["mcp"]
    assert rep["observations"][0]["amount"] == "313116922.00" and src["via"] == "mcp" and no_network == []
    assert rep["retrieved"] == "2026-12-16T03:28:05Z"  # the recording, not a fresh response from the network


def test_replay_in_direct_mode_never_uses_the_network(tmp_path, no_network):
    app = create_app(replay_settings(tmp_path, govtools_mcp=False))
    rep, src = ask_offline(app, "DWSRF obligations to recipients in California in FY2023")
    assert rep["status"] == "answered" and [t["via"] for t in tool_calls(rep)] == ["direct"] and src["via"] == "direct"
    unrecorded, _ = ask_offline(app, "DWSRF obligations to recipients in New York in FY2023")
    assert unrecorded["status"] == "unsupported" and "no recorded" in unrecorded["unsupported_reason"]
    assert no_network == []


def test_replay_fallback_after_a_failed_mcp_start_uses_the_recordings(tmp_path, no_network, monkeypatch):
    seen = []

    def broken(replay=None):
        seen.append(replay)
        return StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(1)"])
    monkeypatch.setattr(mcp_client, "stdio_server", broken)
    rep, _ = ask_offline(create_app(replay_settings(tmp_path)), "DWSRF obligations to recipients in California in FY2023")
    assert seen == [FIXTURES.resolve()]
    assert rep["status"] == "answered" and tool_calls(rep)[0]["via"].startswith("direct (MCP unavailable")
    assert no_network == []


def test_the_recording_flag_survives_reopening_after_replay_is_switched_off(tmp_path, no_network):
    app = create_app(replay_settings(tmp_path, govtools_mcp=False))
    with TestClient(app) as c:
        h = login(c)
        rep = ask(c, h, "What were Clean Water State Revolving Fund obligations in FY2023?", use_model=False)
        assert rep["status"] == "answered" and rep["replayed"] is True
        assert c.get("/api/topic").json()["live_sources"]["replay"] is True
    off = Settings(demo_accounts={"researcher_a": "pw-a"}, db_path=str(tmp_path / "t.db"), live_sources=False)
    with TestClient(create_app(off)) as c:
        h = login(c)
        reopened = c.get(f"/api/reports/{rep['report_id']}", headers=h).json()
        detail = c.get(f"/api/reports/{rep['report_id']}/citations/C1", headers=h).json()
    assert reopened == rep and reopened["replayed"] is True and reopened["citations"][0]["replayed"] is True
    assert detail["replayed"] is True and no_network == []


def test_a_new_retrieval_is_not_marked_as_a_recording():
    """A transport that is not a recording (here a synthetic one) gives replayed=False on both paths."""
    async def call():
        async with Client(build_server(Synthetic())) as c:
            return await c.call_tool("get_obligations", {"scope": scope(states=["CA"]).model_dump()})
    assert run(call()).structured_content["replayed"] is False
    tools = McpTools(build_server(Synthetic()))
    try:
        assert tools.fetch(scope(states=["CA"]), "C1")[0].replayed is False
    finally:
        tools.close()
    assert DirectTools(Synthetic()).fetch(scope(states=["CA"]), "C1")[0].replayed is False
    assert DirectTools(RecordedTransport(FIXTURES)).fetch(scope(states=["CA"]), "C1")[0].replayed is True


def test_a_missing_replay_folder_stops_startup(tmp_path, no_network):
    with pytest.raises(RuntimeError, match="will not fall back to the network"):
        create_app(replay_settings(tmp_path).__class__(db_path=str(tmp_path / "t.db"),
                                                       govtools_replay=str(tmp_path / "nothing-here")))
    assert no_network == []


def test_replay_is_read_from_the_environment(monkeypatch):
    monkeypatch.setattr(main, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("GOVTOOLS_REPLAY", "tests/fixtures/usaspending")
    s = Settings.from_env()
    assert main.replay_folder(s) == FIXTURES.resolve()


def test_a_request_that_times_out_after_dispatch_is_not_sent_again():
    """Review finding 3: the server may already have asked USAspending, so neither path retries it."""
    slow = Counting(delay=1.5)
    tools = FallbackTools(McpTools(build_server(slow), timeout=0.5), DirectTools(slow))
    try:
        with pytest.raises(ToolError, match="did not answer this request"):
            tools.fetch(scope(states=["CA"]), "C1")
        time.sleep(1.6)  # let the abandoned call finish: it must still be the only request
        assert slow.n == 1
        slow.delay = 0  # the next question starts a new session and is answered through MCP
        ev, via = tools.fetch(scope(states=["TX"]), "C2")
        assert via == "mcp" and ev.sha256.startswith("4083af25") and slow.n == 2
    finally:
        tools.close()


def test_a_dispatched_timeout_gives_an_unsupported_report(make_client):
    slow = Counting(delay=1.5)
    c = make_client(live=True, tools=FallbackTools(McpTools(build_server(slow), timeout=0.5), DirectTools(slow)))
    rep = ask(c, login(c), "DWSRF obligations to recipients in California in FY2023", use_model=False)
    assert rep["status"] == "unsupported" and "did not answer" in rep["unsupported_reason"] and not rep["observations"]
    time.sleep(1.6)
    assert slow.n == 1


def test_only_a_failed_start_falls_back():
    t = Counting()
    broken = McpTools(StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(1)"]), timeout=10)
    try:
        ev, via = FallbackTools(broken, DirectTools(t)).fetch(scope(states=["CA"]), "C1")
        assert via.startswith("direct (MCP unavailable: the govtools MCP server did not start") and t.n == 1
    finally:
        broken.close()


def mcp_threads():
    return sum(th.name == "govtools-mcp" and th.is_alive() for th in threading.enumerate())


def test_close_stops_the_event_loop_thread_and_can_repeat():
    """Review finding 4: repeated start/close cycles leave no thread or open loop behind."""
    before = mcp_threads()
    for _ in range(3):
        tools = in_process()
        assert tools.fetch(scope(states=["CA"]), "C1")[0].sha256 == CA_SHA and mcp_threads() == before + 1
        loop = tools._loop
        tools.close()
        tools.close()  # a second close is harmless
        assert mcp_threads() == before and loop.is_closed() and tools._loop is None and tools._thread is None
    tools = in_process()  # a closed client starts again on its next question
    try:
        assert tools.fetch(scope(states=["CA"]), "C1")[1] == "mcp"
    finally:
        tools.close()
    assert mcp_threads() == before
