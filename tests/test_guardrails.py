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
from tests.conftest import login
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
        "max_question_chars": 500, "topic_gate": True, "moderation": True, "failed_attempts_per_15_minutes": 5}
    assert make_client(key="").get("/api/topic").json()["guardrails"]["moderation"] is False
