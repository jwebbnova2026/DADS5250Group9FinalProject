"""Read-only government data tools (expansion plan section 7).

All source rules and guardrails live here, not in the web app or the MCP transport:
scope.py (the shared scope schema and request rules), http.py (endpoint allowlist, timeouts,
size cap, cache, recorded responses) and usaspending.py (the obligations tool).
The MCP server over these tools arrives in build step 4.
"""
