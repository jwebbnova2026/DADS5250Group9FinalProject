"""Read-only government data tools (expansion plan section 7).

All source rules and guardrails live here, not in the web app or the MCP transport:
scope.py (the shared scope schema and request rules), http.py (endpoint allowlist, timeouts,
size cap, cache, recorded responses) and usaspending.py (the obligations tool).
context.py fetches the allowlisted agency pages that explanations quote. mcp_server.py serves these
tools over MCP and mcp_client.py is FastAPI's client for it.
"""
