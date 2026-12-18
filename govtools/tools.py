"""How the app calls the tools: directly, or through our MCP server (expansion plan section 7).

Every implementation has fetch(scope, citation_id) -> (Evidence, via) and context(source_id, listing)
-> (ContextPage, via), where `via` says which path answered ("mcp", "direct", or "direct (MCP
unavailable: ...)"), and `sources`, the curated context list. The guardrails are the same on every
path because they live in govtools, below this layer.
"""

from __future__ import annotations

from typing import Protocol

from .context import ContextPage, Source, get_context, load_sources
from .http import Fetcher, ToolError, Transport
from .scope import Scope
from .usaspending import Evidence, get_obligations


class Tools(Protocol):
    sources: dict[str, Source]

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        """One scope's evidence, or ToolError / NotRepresentable with a code-written reason."""

    def context(self, source_id: str, listing: str) -> tuple[ContextPage, str]:
        """One verified curated page and its excerpts, or ToolError with a code-written reason."""


class DirectTools:
    """The app imports govtools and calls it in-process."""

    def __init__(self, transport: Transport | None = None, fetcher: Fetcher | None = None,
                 sources: dict[str, Source] | None = None):
        self.sources = sources if sources is not None else load_sources()
        self.fetcher = fetcher or Fetcher(transport, pages={s.url for s in self.sources.values()})

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        return get_obligations(scope, self.fetcher, citation_id), "direct"

    def context(self, source_id: str, listing: str) -> tuple[ContextPage, str]:
        source = self.sources.get(source_id)
        if source is None:
            raise ToolError("that source is not on the curated list")
        return get_context(source, self.fetcher, listing), "direct"

    def close(self) -> None:
        pass


class McpUnavailable(Exception):
    """The MCP server could not be started or stopped answering (not a refusal by a tool)."""


class FallbackTools:
    """MCP first; if the server itself is unavailable, the direct path (same guardrails)."""

    def __init__(self, primary, fallback: DirectTools):
        self.primary, self.fallback = primary, fallback
        self.sources = fallback.sources

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        try:
            return self.primary.fetch(scope, citation_id)
        except McpUnavailable as e:
            ev, _ = self.fallback.fetch(scope, citation_id)
            return ev, f"direct (MCP unavailable: {e})"

    def context(self, source_id: str, listing: str) -> tuple[ContextPage, str]:
        try:
            return self.primary.context(source_id, listing)
        except McpUnavailable as e:
            page, _ = self.fallback.context(source_id, listing)
            return page, f"direct (MCP unavailable: {e})"

    def close(self) -> None:
        self.primary.close()
