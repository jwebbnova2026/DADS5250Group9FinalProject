"""Shared test helpers. All tests are offline: the network is blocked below.

Synthetic CSVs here exist only to exercise data rules. They are never shown to users
and can never be marked verified (their SHA-256 differs from the verified extract).
"""

from __future__ import annotations

import csv
import json
import shutil
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import data
from app.main import Settings, create_app
from govtools.http import RecordedTransport

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "usaspending"

COLUMNS = ["assistance_transaction_unique_key", "assistance_award_unique_key", "award_id_fain",
           "modification_number", "action_date", "action_date_fiscal_year", "federal_action_obligation",
           "action_type_description", "recipient_name", "recipient_state_code", "awarding_agency_name",
           "cfda_number", "cfda_title", "last_modified_date", "transaction_description"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch, request):
    if request.node.get_closest_marker("live"):
        return

    real_connect = socket.socket.connect

    def loopback_only(sock, address):
        # asyncio on Windows connects a socket pair over 127.0.0.1; anything else is refused.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real_connect(sock, address)
        raise RuntimeError(f"Network access in an offline test: {address}")

    monkeypatch.setattr(socket.socket, "connect", loopback_only)


def row(key, date, amount, fy=None, award="AWD1", mod="0", recipient="TEST RECIPIENT"):
    if fy is None:
        y, m = int(date[:4]), int(date[5:7])
        fy = y + 1 if m >= 10 else y
    return {"assistance_transaction_unique_key": key, "assistance_award_unique_key": f"ASST_NON_{award}_068",
            "award_id_fain": award, "modification_number": mod, "action_date": date,
            "action_date_fiscal_year": str(fy), "federal_action_obligation": amount,
            "action_type_description": "", "recipient_name": recipient, "recipient_state_code": "ZZ",
            "awarding_agency_name": "Environmental Protection Agency", "cfda_number": "66.468",
            "cfda_title": "", "last_modified_date": "", "transaction_description": "synthetic test row"}


@pytest.fixture
def make_dataset(tmp_path):
    """Write synthetic rows to a CSV and load it, with the real source.json and verification.json."""

    def _make(rows, verification: dict | None | str = "real"):
        path = tmp_path / "extract.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(rows)
        ver = tmp_path / "verification.json"
        if verification == "real":
            shutil.copy(data.VERIFICATION, ver)
        elif verification is not None:
            ver.write_text(json.dumps(verification), encoding="utf-8")
        return data.load_dataset(path, data.SOURCE, ver)

    return _make


class FakeModel:
    """Scripted stand-in for the OpenAI client. Each call pops the next response."""

    def __init__(self, responses, moderation=None):
        self.responses, self.requests = list(responses), []
        self.moderation, self.moderated = moderation, []

    def moderate(self, text):
        """Not flagged unless the test says so: a dict is returned, an Exception instance is raised
        (the check is down), and a callable is called with the text."""
        self.moderated.append(text)
        if isinstance(self.moderation, Exception):
            raise self.moderation
        if callable(self.moderation):
            return self.moderation(text)
        return self.moderation if self.moderation is not None else {"flagged": False, "categories": []}

    def complete(self, messages, tools=None, response_format=None):
        # A snapshot: the caller keeps appending to `messages`, and a test must see what this call received.
        self.requests.append({"messages": list(messages), "tools": tools, "response_format": response_format})
        if not self.responses:
            raise AssertionError("FakeModel ran out of scripted responses")
        r = self.responses.pop(0)
        return r(messages) if callable(r) else r


def interp(**overrides) -> dict:
    base = {"status": "answerable", "topic": "dwsrf", "candidate_listings": [],
            "measure": "obligations", "fiscal_years": [2022, 2023], "year_basis": "fiscal", "states": [],
            "geography_basis": "unspecified", "quarters": [], "months": [], "operation": "values",
            "unsupported_filters": [],
            "clarification_reason": "none", "request_type": "lookup"}
    base.update(overrides)
    return {"content": json.dumps(base), "tool_calls": []}


def tool_call(name="get_fiscal_year_totals", years=(2022, 2023), call_id="call_1") -> dict:
    return {"content": None, "tool_calls": [{"id": call_id, "name": name,
                                             "arguments": json.dumps({"fiscal_years": list(years)})}]}


def final(text) -> dict:
    return {"content": text, "tool_calls": []}


GOOD_TEXT = "DONE"  # the model's closing message after its tool calls; it is never shown


@pytest.fixture
def make_client(tmp_path):
    """Build an API client. `script` is a list of FakeModel responses per model run (or None).

    live=False switches the government tools off (extract only). live=True replays the recorded
    USAspending responses in tests/fixtures/usaspending through the direct path; `transport` replaces
    them, and `tools` replaces the whole tools layer (for example an in-process MCP server).
    """

    def _make(key="test-key", runs_per_day=40, cap=4, scripts=None, dataset=None, live=False, transport=None,
              max_tool_calls=6, tools=None, moderation=None):
        settings = Settings(openai_api_key=key, demo_accounts={"researcher_a": "pw-a", "researcher_b": "pw-b"},
                            invite_code="test-invite", max_model_calls_per_run=cap,
                            model_runs_per_day=runs_per_day, db_path=str(tmp_path / "test.db"),
                            live_sources=live, max_tool_calls_per_run=max_tool_calls)
        queue = list(scripts or [])
        factory = lambda s: FakeModel(queue.pop(0) if queue else [], moderation)  # noqa: E731
        transport = transport or (RecordedTransport(FIXTURES) if live else None)
        return TestClient(create_app(settings, dataset=dataset, model_factory=factory, transport=transport, tools=tools))

    return _make


def login(client, user="researcher_a", pw=None) -> dict:
    pw = pw or {"researcher_a": "pw-a", "researcher_b": "pw-b"}[user]
    token = client.post("/api/login", json={"username": user, "password": pw}).json()["token"]
    return {"Authorization": f"Bearer {token}"}
