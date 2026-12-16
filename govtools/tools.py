"""How the app calls the tools: directly, or through our MCP server (expansion plan section 7).

Every implementation has fetch(scope, citation_id) -> (Evidence, via), where `via` says which path
answered ("mcp", "direct", or "direct (MCP unavailable: ...)"). The guardrails are the same on
every path because they live in govtools, below this layer.
"""

from __future__ import annotations

from typing import Protocol

from .http import Fetcher, Transport
from .scope import Scope
from .usaspending import Evidence, get_obligations


class Tools(Protocol):
    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        """One scope's evidence, or ToolError / NotRepresentable with a code-written reason."""


class DirectTools:
    """The app imports govtools and calls it in-process."""

    def __init__(self, transport: Transport | None = None, fetcher: Fetcher | None = None):
        self.fetcher = fetcher or Fetcher(transport)

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        return get_obligations(scope, self.fetcher, citation_id), "direct"

    def close(self) -> None:
        pass


class McpUnavailable(Exception):
    """The MCP server could not be started or stopped answering (not a refusal by a tool)."""


class FallbackTools:
    """MCP first; if the server itself is unavailable, the direct path (same guardrails)."""

    def __init__(self, primary, fallback: DirectTools):
        self.primary, self.fallback = primary, fallback

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        try:
            return self.primary.fetch(scope, citation_id)
        except McpUnavailable as e:
            ev, _ = self.fallback.fetch(scope, citation_id)
            return ev, f"direct (MCP unavailable: {e})"

    def close(self) -> None:
        self.primary.close()
