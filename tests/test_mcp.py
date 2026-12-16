"""Our MCP server over govtools, and FastAPI as its client (expansion plan section 7, build step 4).

Offline: the server runs in-process (an in-memory MCP session) or as a stdio subprocess that
replays the recorded responses (GOVTOOLS_REPLAY); neither touches the network.
"""

import asyncio
import json
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from govtools.http import RecordedTransport, ToolError
from govtools.mcp_client import McpTools, stdio_server
from govtools.mcp_server import build_server
from govtools.scope import NotRepresentable, Period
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

def test_the_server_offers_one_read_only_tool_with_typed_arguments():
    async def listing():
        async with Client(build_server(RecordedTransport(FIXTURES))) as c:
            return (await c.list_tools()).tools
    [tool] = run(listing())
    assert tool.name == "get_obligations"
    assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint in (None, False)
    assert set(tool.input_schema["properties"]) == {"scope", "citation_id"}
    assert {"response_base64", "response_sha256", "request_body"} <= set(tool.output_schema["properties"])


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
