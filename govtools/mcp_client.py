"""FastAPI's MCP client for our govtools server (expansion plan section 7, build step 4).

McpTools starts `python -m govtools.mcp_server` as a stdio subprocess on first use and keeps one MCP
session open on a background event loop, so FastAPI's synchronous request handlers can call it
without starting a process per question. Tests pass an in-process server instead.

Rules:
- A tool that refuses (allowlist, timeout, unrecorded request, malformed response) returns its
  code-written reason, which is raised here as ToolError: the question gets no figures.
- A server that cannot start, crashes or stops answering raises McpUnavailable, and the session
  is reset, so FallbackTools can use the direct path and the next question retries MCP.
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

from .http import ToolError
from .scope import Scope, spending_over_time_request
from .tools import McpUnavailable
from .usaspending import Evidence

ROOT = Path(__file__).resolve().parents[1]
ERROR_PREFIX = "Error executing tool get_obligations: "


def stdio_server(replay: Path | None = None) -> StdioServerParameters:
    """Parameters that launch our server with this Python. replay: serve recorded responses."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "PYTHONPATH")}
    if replay is not None:
        env["GOVTOOLS_REPLAY"] = str(replay)
    return StdioServerParameters(command=sys.executable, args=["-m", "govtools.mcp_server"], cwd=str(ROOT), env=env)


class McpTools:
    def __init__(self, server=None, timeout: float = 30.0):
        self.server = server if server is not None else stdio_server()
        self.timeout = timeout
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Client | None = None
        self._stop: asyncio.Event | None = None
        self._holder = None

    # ------------------------------------------------------------ session lifecycle

    def _start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, name="govtools-mcp", daemon=True).start()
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
            raise McpUnavailable(f"the govtools MCP server did not start ({why})")

    def _session(self) -> Client:
        with self._lock:
            if self._client is None:
                self._start()
            return self._client

    def _reset(self) -> None:
        with self._lock:
            if self._stop is not None and self._loop is not None:
                self._loop.call_soon_threadsafe(self._stop.set)
            self._client = None

    def close(self) -> None:
        self._reset()
        if self._holder is not None:
            try:
                self._holder.result(self.timeout)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ the tool

    def fetch(self, scope: Scope, citation_id: str) -> tuple[Evidence, str]:
        body = spending_over_time_request(scope)  # NotRepresentable is raised here, before any call
        client = self._session()
        call = client.call_tool("get_obligations", {"scope": scope.model_dump(), "citation_id": citation_id})
        try:
            result = asyncio.run_coroutine_threadsafe(call, self._loop).result(self.timeout)
        except Exception as e:  # noqa: BLE001  transport failure, crash or timeout: not a tool refusal
            self._reset()
            raise McpUnavailable(f"the govtools MCP server stopped answering ({type(e).__name__})") from None
        if result.is_error:
            text = " ".join(getattr(b, "text", "") for b in result.content).strip()
            raise ToolError(text.removeprefix(ERROR_PREFIX) or "the govtools MCP server refused the request")
        sc = result.structured_content or {}
        try:
            raw = base64.b64decode(sc["response_base64"], validate=True)
            ev = Evidence(sc["citation_id"], sc["endpoint"], sc["method"], sc["request_body"], sc["retrieved_at_utc"], raw)
        except (KeyError, TypeError, ValueError):
            raise ToolError("the govtools MCP server returned a malformed result") from None
        if hashlib.sha256(raw).hexdigest() != sc.get("response_sha256") or ev.request_body != body:
            raise ToolError("the govtools MCP server returned evidence that does not match the request")
        return ev, "mcp"
