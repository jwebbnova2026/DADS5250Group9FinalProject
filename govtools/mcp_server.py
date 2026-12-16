"""Our read-only MCP server over govtools (expansion plan section 7, build step 4).

    python -m govtools.mcp_server            # stdio; FastAPI starts it and connects as a client

Built with the official MCP Python SDK (mcp 2.x, MCPServer). It serves the same functions the app
can import directly, so every guardrail (allowlist, timeout, size cap, cache, refusal of unrecorded
requests) lives in govtools and applies on both paths. Lovable never talks to this server.

Tools:
- get_obligations(scope, citation_id): one USAspending spending-over-time request for one scope.
  The structured result carries the saved request and the raw response bytes (base64, so the
  SHA-256 is unchanged). The text result names the scope only, with no amount, so a model that
  reads tool text never sees a figure.

Environment:
- GOVTOOLS_REPLAY=<folder>: replay recorded responses (tests, offline demos) instead of the network.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel

from .http import Fetcher, LiveTransport, RecordedTransport, ToolError, Transport
from .scope import NotRepresentable, Scope
from .usaspending import get_obligations

INSTRUCTIONS = ("Read-only tools for U.S. federal spending from USAspending.gov. Each call fetches one scope: "
                "one program, one whole fiscal year, nationwide or named states. Amounts are returned only in "
                "structured content for the application.")


class ObligationsResult(BaseModel):
    """What get_obligations returns. The app rebuilds Evidence from these fields."""
    citation_id: str
    scope_label: str
    endpoint: str
    method: str
    request_body: dict
    retrieved_at_utc: str
    response_sha256: str
    response_base64: str
    replayed: bool  # True when the server answered from GOVTOOLS_REPLAY recordings


def _label(scope: Scope) -> str:
    where = "nationwide" if scope.geography.basis == "national" else (
        f"{scope.geography.basis.replace('_', ' ')} {', '.join(scope.geography.states)}")
    return f"Assistance Listing {', '.join(scope.program.assistance_listings)}, FY{scope.period.fiscal_year}, {where}"


def build_server(transport: Transport | None = None) -> MCPServer:
    """A server whose tools use `transport` (default: GOVTOOLS_REPLAY if set, else the network)."""
    if transport is None:
        replay = os.environ.get("GOVTOOLS_REPLAY", "").strip()
        transport = RecordedTransport(Path(replay)) if replay else LiveTransport()
    fetcher = Fetcher(transport)
    server = MCPServer("govtools", instructions=INSTRUCTIONS, version="0.4")

    @server.tool(name="get_obligations",
                 description=("Federal obligations for one scope (one Assistance Listing, one whole federal fiscal "
                              "year, nationwide or by state) from the USAspending spending-over-time search."),
                 annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True, idempotent_hint=True))
    def get_obligations_tool(scope: Scope, citation_id: str = "C1") -> Annotated[CallToolResult, ObligationsResult]:
        try:
            ev = get_obligations(scope, fetcher, citation_id)
        except (ToolError, NotRepresentable) as e:  # code-written reasons pass through; anything else is masked
            raise McpToolError(str(e)) from None
        result = ObligationsResult(citation_id=ev.citation_id, scope_label=_label(scope), endpoint=ev.endpoint,
                                   method=ev.method, request_body=ev.request_body, retrieved_at_utc=ev.retrieved_at_utc,
                                   response_sha256=ev.sha256,
                                   response_base64=base64.b64encode(ev.response_bytes).decode("ascii"),
                                   replayed=ev.replayed)
        # The text a model would read names the scope only; the evidence goes to the application.
        text = f"Retrieved {result.scope_label} as citation {ev.citation_id}. The amount is for the application only."
        return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=result.model_dump())

    return server


if __name__ == "__main__":
    build_server().run("stdio")
