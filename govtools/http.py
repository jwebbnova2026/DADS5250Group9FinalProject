"""The only way the tools reach the network (expansion plan sections 7 and 10).

Guardrails, applied the same way whether the app calls the tools directly or (from build step 4)
through our MCP server:
- Endpoint allowlist: a request goes only to an exact (method, URL) pair in ALLOWED. There is no
  arbitrary URL fetch, so a question, a model reply or an API response cannot add a source.
- https only, no redirects (a redirect is refused, so the allowlist cannot be stepped around).
- A timeout, and a cap on response size (MAX_RESPONSE_BYTES).
- A short in-process cache, so a repeated question does not repeat the request.
- No key or account is sent; USAspending needs none.

Transports: LiveTransport talks to the network. RecordedTransport replays recorded responses
byte for byte, so tests and offline demos never touch the network.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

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


class RecordedTransport:
    """Replays responses recorded by scripts/record_usaspending.py.

    `folder` holds <stem>.request.json, <stem>.response.json and index.json, which gives each
    stem's endpoint and retrieval time. A request that was not recorded is refused, never invented.
    """

    replayed = True  # evidence from this transport is marked as a recording, never as a live retrieval

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        index = json.loads((self.folder / "index.json").read_text(encoding="utf-8"))
        self.recorded = {}
        for item in index["recordings"]:
            body = json.loads((self.folder / f"{item['stem']}.request.json").read_text(encoding="utf-8"))
            self.recorded[(item["endpoint"], canonical(body))] = item
        self.calls: list[dict] = []

    def post_json(self, url: str, body: dict, timeout: float) -> tuple[bytes, str]:
        self.calls.append({"url": url, "body": body})
        item = self.recorded.get((url, canonical(body)))
        if item is None:
            raise ToolError("no recorded USAspending response matches this request (offline mode)")
        return (self.folder / f"{item['stem']}.response.json").read_bytes(), item["retrieved_at_utc"]


class Fetcher:
    """Applies the allowlist, the size cap and the cache in front of a transport."""

    def __init__(self, transport: Transport | None = None, timeout: float = TIMEOUT_SECONDS):
        self.transport = transport or LiveTransport()
        self.timeout = timeout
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
