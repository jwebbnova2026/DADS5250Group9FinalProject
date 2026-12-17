"""Input guardrails (expansion plan section 10, build step 5).

They run in this order on every question, before the model, the daily model-run budget or any
government tool is used:

1. clean_question: Unicode NFKC, control and invisible format characters removed (zero-width
   and bidirectional-override characters can hide instructions), whitespace collapsed. The
   5000-character cap is applied to the request as sent (AskIn).
2. topic_gate: a question with no sign of federal spending (no spending or program word, no
   year, no state, no Assistance Listing number) is refused by code, so the assistant cannot be
   used as a general chatbot on the project's key. Anything that might be on topic passes to the
   interpreter, whose topic field and the scope checks decide (assistant.decide).
3. moderate: OpenAI's moderation endpoint (free), only when the model would be used. A flagged
   question is refused with no model call and its text is not saved. If the check itself fails,
   the free offline interpreter answers instead (no text goes to the model unchecked).

Every refusal is logged (logger "app.guardrails") with its check and reason, never the question.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections import deque

from . import assistant

log = logging.getLogger("app.guardrails")

# ---------------------------------------------------------------- 1. cleaning

_SPACES = {"Zs", "Zl", "Zp"}
_DROPPED = {"Cc", "Cf", "Co", "Cs", "Cn"}  # control, format (zero-width, bidi), private use, surrogate, unassigned


def clean_question(text: str) -> str:
    """The question with invisible and control characters removed and whitespace collapsed."""
    out = []
    for ch in unicodedata.normalize("NFKC", text):
        cat = unicodedata.category(ch)
        if ch in "\t\n\r" or cat in _SPACES:
            out.append(" ")
        elif cat not in _DROPPED:
            out.append(ch)
    return " ".join("".join(out).split())


# ---------------------------------------------------------------- 2. topic gate

SPENDING_WORDS = re.compile(
    r"\b(spen[dt]|fund|grant|loan|obligat|outlay|money|dollar|budget|federal|government|program|"
    r"srf|dwsrf|cwsrf|revolving|water|epa|award|appropriat|usaspending|assistance|listing|cfda|"
    r"cost|paid|pay|disburs|allocat|invest|financ|expendit|contract|subsid|aid\b|commit|receiv)",
    re.I)
LISTING_NUMBER = re.compile(r"\b\d{2}\.\d{3}\b")

TOPIC_REFUSAL = ("This assistant answers questions about federal spending, such as obligations of the Drinking "
                 "Water and Clean Water State Revolving Funds. Your question does not mention spending, a "
                 "program, a fiscal year or a state, so it was not sent to the model or the government tools.")


# A request to explain a report's figures ("Explain this comparison in plain English") is on topic: it
# gets the code-written question asking which comparison (grounded explanations).
EXPLAIN_REPORT = re.compile(r"\b(explain|plain english|plain language)\b.*\b(comparison|report|figures?|numbers?|"
                            r"chart|results?|answer|difference|change)\b", re.I)


def on_topic(question: str) -> bool:
    """True if the question might be about federal spending; only clearly unrelated text is False."""
    q = question.lower()
    return bool(SPENDING_WORDS.search(q) or "$" in q or LISTING_NUMBER.search(q) or EXPLAIN_REPORT.search(q)
                or assistant.extract_years(q) or assistant.find_states(question)
                or assistant.find_other_topic(question))


# ---------------------------------------------------------------- 3. moderation

MODERATION_REFUSAL = ("This question was declined by the content check (OpenAI moderation), so it was not answered "
                      "and its text was not saved. Please ask about federal spending.")
WITHHELD = "[withheld: declined by the content check]"


def moderate(make_client, text: str) -> tuple[dict, object | None]:
    """Create the model client and check `text` (exactly what the model would receive).

    Returns (trace step, client). The step has flagged true/false only for an explicit boolean;
    a client that cannot be created, a failed request or an inconclusive result (flagged missing,
    null or not a boolean) gives {"error": ...} and no client, so the caller answers offline.
    """
    step = {"step": "guardrail", "check": "moderation", "by": "OpenAI moderation"}
    try:
        client = make_client()
        result = client.moderate(text)
        flagged = result.get("flagged") if isinstance(result, dict) else None
        if not isinstance(flagged, bool):
            return {**step, "error": "inconclusive result"}, None
        return {**step, "flagged": flagged, "categories": sorted(result.get("categories") or [])}, client
    except Exception as e:  # noqa: BLE001  setup, network or provider failure: the caller answers offline
        return {**step, "error": type(e).__name__}, None


def refused(check: str, reason: str, user: str) -> None:
    log.info("refused check=%s user=%s reason=%s", check, user, reason)


def configure_logging(level: int = logging.INFO) -> None:
    """Make refusals visible under the README's plain `uvicorn ... --factory` start, which configures
    only uvicorn's own loggers. Adds one stderr handler to the "app" logger (once) and sets INFO
    unless a level was already chosen; records still propagate, so tests and hosts can capture them."""
    app_log = logging.getLogger("app")
    if not any(getattr(h, "_app_guardrails", False) for h in app_log.handlers):
        handler = logging.StreamHandler()
        handler._app_guardrails = True
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
        app_log.addHandler(handler)
    if app_log.level == logging.NOTSET:
        app_log.setLevel(level)


# ---------------------------------------------------------------- sign-in and invite attempts

class AttemptLimiter:
    """At most `limit` failed attempts per key in `window` seconds (in memory; the demo runs one process)."""

    def __init__(self, limit: int = 5, window: float = 15 * 60, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.failures: dict[tuple, deque] = {}

    def _recent(self, key: tuple) -> deque:
        """This key's failures inside the window. Keys with none are dropped, so the table stays small."""
        q, now = self.failures.pop(key, deque()), self.clock()
        while q and now - q[0] >= self.window:
            q.popleft()
        if q:
            self.failures[key] = q
        return q

    def blocked_for(self, key: tuple) -> int:
        """Seconds until another attempt is allowed (0: allowed now)."""
        q = self._recent(key)
        return 0 if len(q) < self.limit else max(1, int(self.window - (self.clock() - q[0])) + 1)

    def fail(self, key: tuple) -> None:
        q = self._recent(key)
        q.append(self.clock())
        self.failures[key] = q

    def succeed(self, key: tuple) -> None:
        self.failures.pop(key, None)
