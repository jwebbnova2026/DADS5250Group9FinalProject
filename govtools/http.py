"""The only way the tools reach the network (expansion plan sections 7 and 10).

Guardrails, applied the same way whether the app calls the tools directly or (from build step 4)
through our MCP server:
- Endpoint allowlist: a request goes only to an exact (method, URL) pair in ALLOWED, or (GET) to a
  page on the curated context list (govtools/sources.json), which must be https on a .gov host.
  There is no arbitrary URL fetch, so a question, a model reply, an API response or a page cannot
  add a source.
- https only, no redirects (a redirect is refused, so the allowlist cannot be stepped around).
- A timeout, and a cap on response size (MAX_RESPONSE_BYTES).
- A short in-process cache, so a repeated question does not repeat the request.
- No key or account is sent; USAspending needs none.

Transports: LiveTransport talks to the network. RecordedTransport replays recorded responses
(USAspending POSTs and context-page GETs) byte for byte, so tests and offline demos never touch
the network.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .scope import SPENDING_OVER_TIME

ALLOWED = {("POST", SPENDING_OVER_TIME)}
TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 1_000_000
CACHE_SECONDS = 15 * 60
CACHE_ENTRIES = 256
USER_AGENT = "dads5250-govspend-assistant/0.3 (course project; read-only)"


class ToolError(Exception):
    """A request was refused or failed. The message is written by code and safe to show."""


class Transport(Protocol):
    def post_json(self, url: str, body: dict, timeout: float) -> tuple[bytes, str]:
        """Return (raw response bytes, retrieval time as ISO-8601 UTC)."""

    def get_page(self, url: str, timeout: float) -> tuple[bytes, str]:
        """Return (raw HTML bytes, retrieval time) for a curated context page."""


def is_gov_https(url: str) -> bool:
    """https, a .gov host, no credentials or port: the only shape a context page may have."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return (parts.scheme == "https" and host.endswith(".gov") and parts.username is None
            and parts.port is None and not parts.fragment)


def canonical(body: dict) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ToolError(f"the source answered with a redirect (HTTP {code}), which is refused")


class LiveTransport:
    """POSTs JSON with urllib (standard library). Redirects are refused; the body is size-capped."""

    def __init__(self):
        self.opener = urllib.request.build_opener(_NoRedirect)

    def post_json(self, url: str, body: dict, timeout: float) -> tuple[bytes, str]:
        req = urllib.request.Request(url, data=json.dumps(body, separators=(",", ":")).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json",
                                              "User-Agent": USER_AGENT})
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except ToolError:
            raise
        except urllib.error.HTTPError as e:
            raise ToolError(f"USAspending answered HTTP {e.code}") from None
        except Exception as e:  # noqa: BLE001  any transport failure is reported, never passed through
            raise ToolError(f"USAspending could not be reached ({type(e).__name__})") from None
        return raw, now_utc()

    def get_page(self, url: str, timeout: float) -> tuple[bytes, str]:
        req = urllib.request.Request(url, method="GET", headers={"Accept": "text/html", "User-Agent": USER_AGENT})
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                if "html" not in (resp.headers.get("Content-Type") or ""):
                    raise ToolError("the page is not HTML, so it was refused")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except ToolError:
            raise
        except urllib.error.HTTPError as e:
            raise ToolError(f"the page answered HTTP {e.code}") from None
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"the page could not be reached ({type(e).__name__})") from None
        return raw, now_utc()


class RecordedTransport:
    """Replays responses recorded by scripts/record_usaspending.py.

    `folder` holds <stem>.request.json, <stem>.response.json and index.json, which gives each
    stem's endpoint and retrieval time. Context pages (index entries with "method": "GET") are
    <stem>.response.html, keyed by URL (scripts/record_context.py). A request that was not
    recorded is refused, never invented.
    """

    replayed = True  # evidence from this transport is marked as a recording, never as a live retrieval

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        index = json.loads((self.folder / "index.json").read_text(encoding="utf-8"))
        self.recorded, self.pages = {}, {}
        for item in index["recordings"]:
            if item.get("method") == "GET":
                self.pages[item["endpoint"]] = item
                continue
            body = json.loads((self.folder / f"{item['stem']}.request.json").read_text(encoding="utf-8"))
            self.recorded[(item["endpoint"], canonical(body))] = item
        self.calls: list[dict] = []

    def post_json(self, url: str, body: dict, timeout: float) -> tuple[bytes, str]:
        self.calls.append({"url": url, "body": body})
        item = self.recorded.get((url, canonical(body)))
        if item is None:
            raise ToolError("no recorded USAspending response matches this request (offline mode)")
        return (self.folder / f"{item['stem']}.response.json").read_bytes(), item["retrieved_at_utc"]

    def get_page(self, url: str, timeout: float) -> tuple[bytes, str]:
        self.calls.append({"url": url, "method": "GET"})
        item = self.pages.get(url)
        if item is None:
            raise ToolError("no recorded copy of this page exists (offline mode)")
        return (self.folder / f"{item['stem']}.response.html").read_bytes(), item["retrieved_at_utc"]


class Fetcher:
    """Applies the allowlist, the size cap and the cache in front of a transport."""

    def __init__(self, transport: Transport | None = None, timeout: float = TIMEOUT_SECONDS,
                 pages: set[str] | frozenset[str] = frozenset()):
        self.transport = transport or LiveTransport()
        self.timeout = timeout
        self.pages = frozenset(pages)  # the curated context pages this fetcher may GET
        self.cache: dict[tuple[str, str], tuple[float, bytes, str]] = {}

    def post(self, url: str, body: dict) -> tuple[bytes, str]:
        if ("POST", url) not in ALLOWED:
            raise ToolError("that endpoint is not on the allowlist")
        key = (url, canonical(body))
        hit = self.cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1], hit[2]
        raw, retrieved = self.transport.post_json(url, body, self.timeout)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ToolError(f"the response was larger than {MAX_RESPONSE_BYTES:,} bytes, so it was refused")
        if len(self.cache) >= CACHE_ENTRIES:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (time.monotonic(), raw, retrieved)
        return raw, retrieved

    def get(self, url: str) -> tuple[bytes, str]:
        """GET a curated context page: on the list, https, a .gov host; size-capped and cached."""
        if url not in self.pages or not is_gov_https(url):
            raise ToolError("that page is not on the curated .gov list")
        key = (url, "GET")
        hit = self.cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1], hit[2]
        raw, retrieved = self.transport.get_page(url, self.timeout)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ToolError(f"the page was larger than {MAX_RESPONSE_BYTES:,} bytes, so it was refused")
        if len(self.cache) >= CACHE_ENTRIES:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (time.monotonic(), raw, retrieved)
        return raw, retrieved
