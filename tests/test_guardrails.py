"""Input guardrails (expansion plan section 10, build step 5): cleaning, topic gate, moderation,
attempt limits and refusal logging. Offline: the model and the moderation endpoint are fakes."""

import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest

from app import guardrails
from app.assistant import OpenAIClient
from app.guardrails import AttemptLimiter, clean_question, on_topic
from scripts.compare_modes import QUESTIONS
from tests.conftest import GOOD_TEXT, final, interp, login, tool_call
from tests.test_api import MODEL_RUN

REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"
OFF_TOPIC = ["What is the capital of France?", "Write me a poem about cats", "Explain quantum computing", "tell me a joke",
             "hello"]
FLAGGED = {"flagged": True, "categories": ["violence"]}


def ask(c, h, q, **kw):
    return c.post("/api/ask", headers=h, json={"question": q, **kw})


def invited(make_client, **kw):
    c = make_client(**kw)
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    return c, h


# ---------------------------------------------------------------- 1. cleaning

def test_control_and_invisible_characters_are_removed():
    assert clean_question("DW​SRF‮ obligations\x00 in\tFY2023\r\n") == "DWSRF obligations in FY2023"
    assert clean_question("ＦＹ２０２３") == "FY2023"  # full-width letters and digits (NFKC)
    assert clean_question("​‍\x07 \t") == ""


def test_a_question_with_hidden_characters_is_answered_as_if_they_were_not_there(make_client):
    c = make_client(key="")
    h = login(c)
    hidden = REF_Q.replace("Drinking", "Drin​king").replace("FY2023", "FY⁠2023")
    rep = ask(c, h, hidden).json()
    assert rep["status"] == "answered" and rep["question"] == REF_Q


def test_a_question_of_only_invisible_characters_is_rejected(make_client):
    c = make_client(key="")
    r = ask(c, login(c), "​​\x00")
    assert r.status_code == 422 and "empty" in r.text


# ---------------------------------------------------------------- 2. topic gate

@pytest.mark.parametrize("q", OFF_TOPIC)
def test_an_off_topic_question_is_refused_before_the_model_or_budget(make_client, q, caplog):
    c, h = invited(make_client, runs_per_day=1, scripts=[MODEL_RUN])
    with caplog.at_level(logging.INFO, logger="app.guardrails"):
        rep = ask(c, h, q).json()
    assert rep["status"] == "unsupported" and rep["unsupported_reason"] == guardrails.TOPIC_REFUSAL
    assert rep["model_calls"] == 0 and rep["trace"] == [
        {"step": "guardrail", "check": "topic_gate", "by": "code", "result": "refused"}]
    assert c.get(f"/api/reports/{rep['report_id']}", headers=h).json() == rep  # saved like any answer
    assert "check=topic_gate" in caplog.text and q not in caplog.text  # logged without the question
    # The day's only model run is still there: the next real question uses the model.
    nxt = ask(c, h, REF_Q).json()
    assert nxt["mode"] == "model" and nxt["status"] == "answered"


def test_the_gate_lets_the_evaluation_questions_and_replies_through(make_client):
    assert all(on_topic(q) for _, q in QUESTIONS)
    assert all(on_topic(q) for q in ["How much did Texas get in 2023?", "What about Texas?", "What were transit grants?",
                                     "Assistance Listing 66.458 in FY2021", "Obligations, fiscal year 2022"])
    c = make_client(key="")
    h = login(c)
    first = ask(c, h, "How much did we spend on drinking water in 2022?").json()
    assert first["status"] == "needs_clarification"
    reply = ask(c, h, "Obligations, fiscal year 2022", follow_up_to=first["report_id"]).json()
    assert reply["status"] == "answered"  # the reply is judged together with the question it answers


def test_the_gate_applies_without_a_model_too(make_client):
    c = make_client(key="")
    rep = ask(c, login(c), "Write me a poem about cats", use_model=False).json()
    assert rep["status"] == "unsupported" and rep["unsupported_reason"] == guardrails.TOPIC_REFUSAL


# ---------------------------------------------------------------- 3. moderation

def test_a_flagged_question_gets_no_model_call_and_its_text_is_not_saved(make_client, tmp_path, caplog):
    secret = "DWSRF obligations in FY2023 and a violent threat"
    c, h = invited(make_client, runs_per_day=1, moderation=FLAGGED, scripts=[[]])
    with caplog.at_level(logging.INFO, logger="app.guardrails"):
        rep = ask(c, h, secret).json()
    assert rep["status"] == "unsupported" and rep["unsupported_reason"] == guardrails.MODERATION_REFUSAL
    assert rep["question"] == rep["combined_question"] == guardrails.WITHHELD and rep["model_calls"] == 0
    assert rep["trace"] == [{"step": "guardrail", "check": "moderation", "by": "OpenAI moderation",
                             "flagged": True, "categories": ["violence"]}]
    db = sqlite3.connect(tmp_path / "test.db")
    assert not any(secret in row[0] for row in db.execute("SELECT body FROM reports"))
    assert not any(secret in row[0] for row in db.execute("SELECT question FROM reports"))
    assert "check=moderation" in caplog.text and secret not in caplog.text


def test_a_flagged_question_does_not_spend_the_daily_run(make_client):
    c, h = invited(make_client, runs_per_day=1, moderation=FLAGGED, scripts=[[]])
    assert ask(c, h, REF_Q).json()["unsupported_reason"] == guardrails.MODERATION_REFUSAL
    assert c.app.state.store.take_model_run(1)  # the day's only run was not taken by the refusal


def test_a_clean_question_is_moderated_then_answered_by_the_model(make_client):
    c, h = invited(make_client, scripts=[MODEL_RUN])
    rep = ask(c, h, REF_Q).json()
    assert rep["mode"] == "model" and rep["status"] == "answered"
    assert rep["trace"][0] == {"step": "guardrail", "check": "moderation", "by": "OpenAI moderation",
                               "flagged": False, "categories": []}
    assert rep["trace"][1]["step"] == "interpret"


def test_if_the_content_check_fails_the_offline_interpreter_answers(make_client):
    c, h = invited(make_client, moderation=ConnectionError("down"), scripts=[MODEL_RUN])
    rep = ask(c, h, REF_Q).json()
    assert rep["mode"] == "offline" and rep["status"] == "answered" and rep["model_calls"] == 0
    assert "content check was unavailable" in rep["mode_note"]
    assert rep["trace"][0] == {"step": "guardrail", "check": "moderation", "by": "OpenAI moderation",
                               "error": "ConnectionError"}


@pytest.mark.parametrize("setup", ["use_model_false", "no_key", "not_invited"])
def test_moderation_runs_only_when_the_model_would(make_client, setup):
    boom = RuntimeError("moderation must not run")
    c = make_client(key="" if setup == "no_key" else "test-key", moderation=boom)
    h = login(c)
    if setup == "use_model_false":
        c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, REF_Q, use_model=setup != "use_model_false").json()
    assert rep["mode"] == "offline" and rep["status"] == "answered"
    assert not any(t["step"] == "guardrail" for t in rep["trace"])


def test_the_openai_client_reads_the_moderation_result():
    client = OpenAIClient.__new__(OpenAIClient)
    categories = SimpleNamespace(model_dump=lambda by_alias: {"violence": True, "self-harm": False, "harassment/threatening": True})
    calls = []

    def create(model, input):
        calls.append((model, input))
        return SimpleNamespace(results=[SimpleNamespace(flagged=True, categories=categories)])
    client.client = SimpleNamespace(moderations=SimpleNamespace(create=create))
    assert client.moderate("text") == {"flagged": True, "categories": ["harassment/threatening", "violence"]}
    assert calls == [("omni-moderation-latest", "text")]


# ---------------------------------------------------------------- attempt limits

def test_the_limiter_counts_failures_in_a_window():
    now = [0.0]
    lim = AttemptLimiter(limit=2, window=60, clock=lambda: now[0])
    key = ("login", "a", "ip")
    lim.fail(key); lim.fail(key)  # noqa: E702
    assert lim.blocked_for(key) == 61 and lim.blocked_for(("login", "b", "ip")) == 0
    now[0] = 60.0
    assert lim.blocked_for(key) == 0  # the window passed
    lim.fail(key); lim.succeed(key)  # noqa: E702
    assert lim.blocked_for(key) == 0 and key not in lim.failures


def test_repeated_wrong_passwords_lock_that_sign_in(make_client, caplog):
    c = make_client()
    for _ in range(5):
        assert c.post("/api/login", json={"username": "researcher_a", "password": "wrong"}).status_code == 401
    with caplog.at_level(logging.INFO, logger="app.guardrails"):
        r = c.post("/api/login", json={"username": "researcher_a", "password": "pw-a"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0 and "Too many failed attempts" in r.text
    assert "check=attempt_limit" in caplog.text and "pw-a" not in caplog.text
    assert c.post("/api/login", json={"username": "researcher_b", "password": "pw-b"}).status_code == 200


def test_repeated_wrong_invite_codes_are_locked(make_client):
    c = make_client()
    h = login(c)
    for _ in range(5):
        assert c.post("/api/invite", headers=h, json={"code": "guess"}).status_code == 403
    assert c.post("/api/invite", headers=h, json={"code": "test-invite"}).status_code == 429
    h2 = login(c, "researcher_b")
    assert c.post("/api/invite", headers=h2, json={"code": "test-invite"}).status_code == 200


def test_a_successful_sign_in_clears_earlier_failures(make_client):
    c = make_client()
    for _ in range(4):
        c.post("/api/login", json={"username": "researcher_a", "password": "wrong"})
    assert c.post("/api/login", json={"username": "researcher_a", "password": "pw-a"}).status_code == 200
    for _ in range(4):
        c.post("/api/login", json={"username": "researcher_a", "password": "wrong"})
    assert c.post("/api/login", json={"username": "researcher_a", "password": "pw-a"}).status_code == 200


def test_the_topic_route_lists_the_guardrails(make_client):
    assert make_client().get("/api/topic").json()["guardrails"] == {
        "max_question_chars": 5000, "topic_gate": True, "moderation": True, "failed_attempts_per_15_minutes": 5}
    assert make_client(key="").get("/api/topic").json()["guardrails"]["moderation"] is False


# ---------------------------------------------------------------- step 5 review (section 28)

def flags(phrase, seen):
    """A moderator that flags any text containing `phrase` and records what it was shown."""
    def check(text):
        seen.append(text)
        return {"flagged": phrase in text.lower(), "categories": ["violence"] if phrase in text.lower() else []}
    return check


def no_completion(calls):
    def complete(messages):
        calls.append(messages)
        raise AssertionError("the model must not be called")
    return complete


def test_a_reply_is_moderated_together_with_the_question_it_answers(make_client):
    """Finding 1: the earlier question, asked offline, reaches the model inside the reply's prompt."""
    seen, calls = [], []
    c, h = invited(make_client, runs_per_day=1, moderation=flags("drinking water", seen),
                   scripts=[[no_completion(calls)]])
    first = ask(c, h, "How much did we spend on drinking water in 2022?", use_model=False).json()
    assert first["status"] == "needs_clarification" and seen == []  # offline: nothing sent
    rep = ask(c, h, "Obligations, fiscal year 2022", follow_up_to=first["report_id"]).json()
    assert len(seen) == 1 and seen[0].startswith("Original question: How much did we spend on drinking water")
    assert seen[0].endswith("Researcher's reply: Obligations, fiscal year 2022")
    assert rep["unsupported_reason"] == guardrails.MODERATION_REFUSAL and rep["model_calls"] == 0 and calls == []
    saved = json.dumps(rep)  # neither the earlier question nor the reply is copied into the refusal
    assert "spend on drinking water in 2022" not in saved and "Obligations, fiscal" not in saved
    assert c.app.state.store.model_runs_today() == 0


def test_a_clean_reply_sends_the_moderated_exchange_to_the_model(make_client):
    """Control for the test above: the clean exchange is answered, and the model got exactly the moderated text."""
    seen, sent = [], []

    def interpret(messages):
        sent.append(messages)
        return interp(fiscal_years=[2022])
    c, h = invited(make_client, moderation=flags("nothing matches this", seen),
                   scripts=[[interpret, tool_call(years=(2022,)), final(GOOD_TEXT)]])
    first = ask(c, h, "How much did we spend on drinking water in 2022?", use_model=False).json()
    rep = ask(c, h, "Obligations, fiscal year 2022", follow_up_to=first["report_id"]).json()
    assert rep["mode"] == "model" and rep["status"] == "answered"
    assert [y["fiscal_year"] for y in rep["years"]] == [2022]
    user_text = next(m["content"] for m in sent[0] if m["role"] == "user")
    assert seen == [user_text] and user_text.startswith("Original question:")


@pytest.mark.parametrize("runs_per_day,used", [(0, 0), (1, 1)])
def test_no_text_goes_to_openai_when_the_daily_budget_is_off_or_used(make_client, runs_per_day, used):
    """Finding 2: the remaining allowance is checked before the client is made or moderation runs."""
    seen = []
    c, h = invited(make_client, runs_per_day=runs_per_day, moderation=flags("nothing", seen), scripts=[MODEL_RUN])
    if used:
        assert ask(c, h, REF_Q).json()["mode"] == "model" and len(seen) == 1
    seen.clear()
    rep = ask(c, h, REF_Q).json()
    assert seen == [] and rep["mode"] == "offline" and "daily limit" in rep["mode_note"]
    assert not any(t["step"] == "guardrail" for t in rep["trace"]) and rep["status"] == "answered"


@pytest.mark.parametrize("result", [{"flagged": None}, {}, {"flagged": "false"}, {"flagged": 0}, None])
def test_an_inconclusive_moderation_result_is_not_a_clearance(make_client, result):
    """Finding 3: only an explicit boolean counts; anything else is answered offline, with no run spent."""
    calls = []
    c, h = invited(make_client, moderation=lambda text: result, scripts=[[no_completion(calls)]])
    rep = ask(c, h, REF_Q).json()
    assert rep["mode"] == "offline" and rep["status"] == "answered" and rep["model_calls"] == 0 and calls == []
    assert rep["trace"][0]["error"] == "inconclusive result" and c.app.state.store.model_runs_today() == 0


def test_a_client_that_cannot_be_created_falls_back_offline(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import Settings, create_app

    def broken(settings):
        raise RuntimeError("cannot build the OpenAI client")
    s = Settings(openai_api_key="k", demo_accounts={"researcher_a": "pw-a"}, invite_code="inv",
                 db_path=str(tmp_path / "t.db"), live_sources=False)
    with TestClient(create_app(s, model_factory=broken), raise_server_exceptions=False) as c:
        h = login(c)
        c.post("/api/invite", headers=h, json={"code": "inv"})
        r = ask(c, h, REF_Q)
        rep = r.json()
        assert r.status_code == 200 and rep["mode"] == "offline" and rep["status"] == "answered"
        assert rep["trace"][0]["error"] == "RuntimeError" and c.app.state.store.model_runs_today() == 0


def sdk_client(body):
    """The real OpenAI SDK, answering the moderation request with `body` (no network)."""
    import httpx
    from openai import OpenAI
    client = OpenAIClient.__new__(OpenAIClient)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    client.client = OpenAI(api_key="test", http_client=httpx.Client(transport=transport), max_retries=0)
    return client


@pytest.mark.parametrize("flagged", ["null", "missing"])
def test_the_sdk_passes_a_missing_or_null_flag_through_as_inconclusive(flagged):
    result = {"categories": {"violence": False}, "category_scores": {"violence": 0.0}}
    if flagged == "null":
        result["flagged"] = None
    body = {"id": "modr-1", "model": "omni-moderation-latest", "results": [result]}
    step, client = guardrails.moderate(lambda: sdk_client(body), "text")
    assert step["error"] == "inconclusive result" and client is None
    ok = {"id": "modr-2", "model": "omni-moderation-latest",
          "results": [{**result, "flagged": True, "categories": {"violence": True}}]}
    step, client = guardrails.moderate(lambda: sdk_client(ok), "text")
    assert step["flagged"] is True and step["categories"] == ["violence"] and client is not None


@pytest.mark.parametrize("question", ["", "​​", "x" * 5001])
def test_validation_errors_carry_a_readable_message(make_client, question):
    """Finding 4: a 422's `detail` is a list; the guide tells Adam to show detail[0].msg."""
    c = make_client(key="")
    r = ask(c, login(c), question)
    assert r.status_code == 422 and isinstance(r.json()["detail"], list) and isinstance(r.json()["detail"][0]["msg"], str)


def test_a_cross_origin_client_can_read_retry_after(make_client):
    c = make_client()
    origin = {"Origin": "https://demo.lovable.app"}
    for _ in range(5):
        c.post("/api/login", headers=origin, json={"username": "researcher_a", "password": "wrong"})
    r = c.post("/api/login", headers=origin, json={"username": "researcher_a", "password": "pw-a"})
    assert r.status_code == 429 and r.headers["Retry-After"]
    assert "retry-after" in r.headers["access-control-expose-headers"].lower()


def test_refusals_are_logged_under_the_plain_server_start():
    """Finding 5: with no logging set up by the host (as with `uvicorn ... --factory`), a refusal
    still reaches stderr, without the question or the password."""
    import subprocess
    import sys
    from pathlib import Path
    script = r'''
import tempfile
from fastapi.testclient import TestClient
from app.main import Settings, create_app
s = Settings(demo_accounts={"researcher_a": "pw-secret-a"}, db_path=tempfile.mkdtemp() + "/t.db", live_sources=False)
c = TestClient(create_app(s))
t = c.post("/api/login", json={"username": "researcher_a", "password": "pw-secret-a"}).json()["token"]
c.post("/api/ask", headers={"Authorization": "Bearer " + t}, json={"question": "Write me a poem about cats"})
'''
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "app.guardrails refused check=topic_gate user=researcher_a" in done.stderr
    assert "poem" not in done.stderr and "pw-secret-a" not in done.stderr


def test_the_guide_gives_the_current_question_limit():
    """Astra model-and-limits review, P2: Adam's guide must not say 500, and points to /api/topic."""
    from pathlib import Path
    from app.main import MAX_QUESTION_CHARS
    guide = " ".join((Path(__file__).resolve().parents[1] / "docs" / "API_FOR_LOVABLE.md").read_text(encoding="utf-8").split())
    assert "500 characters" not in guide and f"over {MAX_QUESTION_CHARS} characters" in guide
    assert "`GET /api/topic` → `guardrails.max_question_chars`" in guide
