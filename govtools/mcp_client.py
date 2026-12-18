"""FastAPI's MCP client for our govtools server (expansion plan section 7, build step 4).

McpTools starts `python -m govtools.mcp_server` as a stdio subprocess on first use and keeps one MCP
session open on a background event loop, so FastAPI's synchronous request handlers can call it
without starting a process per question. Tests pass an in-process server instead.

Rules:
- A tool that refuses (allowlist, timeout, unrecorded request, malformed response) returns its
  code-written reason, which is raised here as ToolError: the question gets no figures.
- A server that cannot start raises McpUnavailable before any request is sent, so FallbackTools
  can use the direct path. A request that was sent and then times out or loses its server raises
  ToolError instead: it may already have reached USAspending, so it is never sent again. Either
  way the session is reset and the next question starts a new server.
- close() stops the session, the subprocess, the event loop and its thread; it is safe to repeat.
- The evidence is rebuilt from the structured result and checked: the response bytes must hash to
  the SHA-256 the server reported, and the request body must be the one govtools builds for the scope.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import sys
import threading
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from .context import ContextPage, load_sources
from .http import ToolError
from .scope import Scope, spending_over_time_request
from .tools import McpUnavailable
from .usaspending import Evidence

ROOT = Path(__file__).resolve().parents[1]
ERROR_PREFIX = "Error executing tool {}: "


def stdio_server(replay: Path | None = None) -> StdioServerParameters:
    """Parameters that launch our server with this Python. replay: serve recorded responses."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "PYTHONPATH")}
    if replay is not None:
        env["GOVTOOLS_REPLAY"] = str(replay)
    return StdioServerParameters(command=sys.executable, args=["-m", "govtools.mcp_server"], cwd=str(ROOT), env=env)


class McpTools:
    def __init__(self, server=None, timeout: float = 30.0, sources=None):
        self.server = server if server is not None else stdio_server()
        self.timeout = timeout
        self.sources = sources if sources is not None else load_sources()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: Client | None = None
        self._stop: asyncio.Event | None = None
        self._holder = None

    # ------------------------------------------------------------ session lifecycle

    def _start(self) -> None:
        """Open the session. Any failure here happens before a request is sent: McpUnavailable."""
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="govtools-mcp", daemon=True)
            self._thread.start()
        started = threading.Event()
        failure: list[BaseException] = []

        async def hold() -> None:
            self._stop = asyncio.Event()
            try:
                async with Client(self.server, read_timeout_seconds=self.timeout) as client:
                    self._client = client
                    started.set()
                    await self._stop.wait()
            except BaseException as e:  # noqa: BLE001  reported to the caller as McpUnavailable
                failure.append(e)
            finally:
                self._client = None
                started.set()

        self._holder = asyncio.run_coroutine_threadsafe(hold(), self._loop)
        if not started.wait(self.timeout) or self._client is None:
            why = type(failure[0]).__name__ if failure else "timed out starting"
            self._end_session()
            raise McpUnavailable(f"the govtools MCP server did not start ({why})")

    def _session(self) -> Client:
        with self._lock:
            if self._client is None:
                self._start()
            return self._client

    def _end_session(self) -> None:
        """Ask the session holder to exit (this stops the subprocess) and wait for it. Lock held or not needed."""
        if self._stop is not None and self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._holder is not None:
            try:
                self._holder.result(self.timeout)
            except BaseException:  # noqa: BLE001  the holder reports its own failure; nothing to add here
                self._holder.cancel()
        self._client = self._stop = self._holder = None

    def _reset(self) -> None:
        with self._lock:
            self._end_session()

    def close(self) -> None:
        """Stop the session, the event loop and its thread. Safe to call more than once."""
        with self._lock:
            self._end_session()
            loop, thread = self._loop, self._thread
            self._loop = self._thread = None
        if loop is None:
            return
        if not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(self.timeout)
        if not loop.is_running() and not loop.is_closed():
            loop.close()

    # ------------------------------------------------------------ the tool

    def _call(self, tool: str, arguments: dict):
        """One tool call. A failure after the request was sent is a ToolError and is never retried."""
        client = self._session()
        future = asyncio.run_coroutine_threadsafe(client.call_tool(tool, arguments), self._loop)
        try:
            result = future.result(self.timeout)
        except Exception as e:  # noqa: BLE001  timeout, crash or lost connection after the request was sent
            # The server may already have sent the request, so nothing retries it: the session is reset
            # (the next question starts a new server) and this request gets no result.
            future.cancel()
            self._reset()
            raise ToolError(f"the govtools MCP server did not answer this request ({type(e).__name__})") from None
        if result.is_error:
            text = " ".join(getattr(b, "text", "") for b in result.content).strip()
            raise ToolError(text.removeprefix(ERROR_PREFIX.format(tool)) or "the govtools MCP server refused the request")
        return result.structured_content or {}

    def context(self, source_id: str, listing: str) -> tuple[ContextPage, str]:
        source = self.sources.get(source_id)
        if source is None:
            raise ToolError("that source is not on the curated list")
        sc = self._call("get_context", {"source_id": source_id, "listing": listing})
        try:
            page = ContextPage(**{k: sc[k] for k in ("source_id", "agency", "title", "url", "retrieved_at_utc",
                                                     "response_sha256", "replayed", "excerpts", "dropped_instructions")})
            ok = (isinstance(page.replayed, bool) and isinstance(page.excerpts, list)
                  and all(isinstance(x, dict) and isinstance(x.get("text"), str) and isinstance(x.get("explains"), list)
                          for x in page.excerpts))
        except (KeyError, TypeError):
            ok = False
        if not ok:
            raise ToolError("the govtools MCP server returned a malformed result")
        if (page.source_id, page.url, page.title) != (source.id, source.url, source.title):
            raise ToolError("the govtools MCP server returned a page that does not match the request")
        return page, "mcp"

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        body = spending_over_time_request(scope)  # NotRepresentable is raised here, before any call
        sc = self._call("get_obligations", {"scope": scope.model_dump(), "citation_id": citation_id})
        try:
            raw = base64.b64decode(sc["response_base64"], validate=True)
            if not isinstance(sc["replayed"], bool):
                raise TypeError("replayed")
            ev = Evidence(sc["citation_id"], sc["endpoint"], sc["method"], sc["request_body"], sc["retrieved_at_utc"],
                          raw, replayed=sc["replayed"])
        except (KeyError, TypeError, ValueError):
            raise ToolError("the govtools MCP server returned a malformed result") from None
        if hashlib.sha256(raw).hexdigest() != sc.get("response_sha256") or ev.request_body != body:
            raise ToolError("the govtools MCP server returned evidence that does not match the request")
        return ev, "mcp"
