"""API behaviour: sign-in, private reports, invites, cost limits, and chart-to-row reconciliation."""

from decimal import Decimal

from tests.conftest import GOOD_TEXT, final, interp, login, tool_call

REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"
MODEL_RUN = [interp(), tool_call(), final(GOOD_TEXT)]


def ask(client, headers, q=REF_Q, **kw):
    r = client.post("/api/ask", headers=headers, json={"question": q, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_sign_in_required(make_client):
    c = make_client()
    assert c.post("/api/ask", json={"question": REF_Q}).status_code == 401
    assert c.post("/api/login", json={"username": "researcher_a", "password": "wrong"}).status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_every_chart_total_reconciles_to_the_rows_the_user_can_open(make_client):
    c = make_client()
    h = login(c)
    rep = ask(c, h)
    assert rep["status"] == "answered"
    for bar, year, cite in zip(rep["chart"]["bars"], rep["years"], rep["citations"]):
        assert bar["total"] == year["total"]
        assert year["total_display"] in rep["answer"]
        detail = c.get(cite["detail_path"], headers=h).json()
        assert detail["reconciles"] is True
        assert Decimal(detail["rows_sum"]) == Decimal(bar["total"]) == sum(Decimal(r["obligation"]) for r in detail["rows"])
        assert len(detail["rows"]) == year["row_count"] == detail["row_count"]
        assert detail["verified"] is True
    assert [y["total"] for y in rep["years"]] == ["3139360952.00", "5733901617.00"]


def test_reports_are_private_to_their_account(make_client):
    c = make_client()
    a, b = login(c, "researcher_a"), login(c, "researcher_b")
    rid = ask(c, a)["report_id"]
    assert c.get(f"/api/reports/{rid}", headers=a).status_code == 200
    assert c.get(f"/api/reports/{rid}", headers=b).status_code == 404
    assert c.get(f"/api/reports/{rid}/years/2022", headers=b).status_code == 404
    assert c.post("/api/ask", headers=b, json={"question": "obligations", "follow_up_to": rid}).status_code == 404
    assert [r["report_id"] for r in c.get("/api/reports", headers=a).json()["reports"]] == [rid]
    assert c.get("/api/reports", headers=b).json()["reports"] == []


def test_paid_model_needs_an_invite(make_client):
    c = make_client(scripts=[MODEL_RUN])
    h = login(c)
    first = ask(c, h)
    assert first["mode"] == "offline" and "invite" in first["mode_note"]
    assert c.post("/api/invite", headers=h, json={"code": "wrong"}).status_code == 403
    assert c.post("/api/invite", headers=h, json={"code": "test-invite"}).json() == {"invited": True}
    second = ask(c, h)
    assert second["mode"] == "model" and second["model_calls"] == 2
    assert second["evidence_by"] == "model" and second["tool_fallback"] is False


def test_no_key_means_offline_even_when_invited(make_client):
    c = make_client(key="")
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h)
    assert rep["mode"] == "offline" and "OPENAI_API_KEY" in rep["mode_note"]


def test_project_daily_limit_is_shared_and_there_is_no_per_account_quota(make_client):
    c = make_client(runs_per_day=3, scripts=[MODEL_RUN, MODEL_RUN, MODEL_RUN])
    a, b = login(c, "researcher_a"), login(c, "researcher_b")
    for h in (a, b):
        c.post("/api/invite", headers=h, json={"code": "test-invite"})
    modes = [ask(c, a)["mode"], ask(c, a)["mode"], ask(c, a)["mode"]]  # one account may use all 3
    assert modes == ["model", "model", "model"]
    blocked = ask(c, b)
    assert blocked["mode"] == "offline" and "daily limit of 3" in blocked["mode_note"]
    assert blocked["status"] == "answered"  # still answered, for free
    assert c.get("/api/me", headers=b).json()["model_runs_left_today"] == 0


def test_with_no_daily_limit_model_runs_never_run_out(make_client):
    """MODEL_RUNS_PER_DAY unset: no project-wide cap, but runs are still counted."""
    c = make_client(runs_per_day=None, scripts=[MODEL_RUN] * 5)
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    assert [ask(c, h)["mode"] for _ in range(5)] == ["model"] * 5
    assert c.app.state.store.model_runs_today() == 5
    assert c.get("/api/me", headers=h).json()["model_runs_left_today"] is None


def no_local_env(monkeypatch):
    """Settings.from_env without the developer's .env and without these variables."""
    from app import main
    monkeypatch.setattr(main, "load_dotenv", lambda *a, **k: None)
    for var in ("OPENAI_MODEL", "MAX_MODEL_CALLS_PER_RUN", "MODEL_RUNS_PER_DAY"):
        monkeypatch.delenv(var, raising=False)


def test_default_model_and_limits(monkeypatch):
    from app.main import Settings
    no_local_env(monkeypatch)
    for s in (Settings(), Settings.from_env()):
        assert (s.openai_model, s.max_model_calls_per_run, s.model_runs_per_day) == ("gpt-5.4", 25, None)
    for var in ("OPENAI_MODEL", "MAX_MODEL_CALLS_PER_RUN", "MODEL_RUNS_PER_DAY"):
        monkeypatch.setenv(var, "")  # blank lines in .env mean the defaults too
    s = Settings.from_env()
    assert (s.openai_model, s.max_model_calls_per_run, s.model_runs_per_day) == ("gpt-5.4", 25, None)
    monkeypatch.setenv("MODEL_RUNS_PER_DAY", "0")  # 0 still switches the model off
    assert Settings.from_env().model_runs_per_day == 0
    monkeypatch.setenv("MODEL_RUNS_PER_DAY", "12")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("MAX_MODEL_CALLS_PER_RUN", "4")
    s = Settings.from_env()
    assert (s.openai_model, s.max_model_calls_per_run, s.model_runs_per_day) == ("gpt-5.4-mini", 4, 12)


def test_the_mode_comparison_uses_the_apps_model_and_cap(monkeypatch, capsys):
    """Scripts/compare_modes.py reads Settings.from_env, no network."""
    from scripts import compare_modes
    no_local_env(monkeypatch)
    assert compare_modes.model_config() == ("gpt-5.4", 25)
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("MAX_MODEL_CALLS_PER_RUN", "4")
    assert compare_modes.model_config() == ("gpt-5.4-mini", 4)
    monkeypatch.delenv("OPENAI_MODEL")
    monkeypatch.delenv("MAX_MODEL_CALLS_PER_RUN")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    clients, caps = [], []
    monkeypatch.setattr(compare_modes.assistant, "OpenAIClient", lambda key, model: clients.append((key, model)) or object())
    monkeypatch.setattr(compare_modes.assistant, "CappedModel",
                        lambda client, cap: caps.append(cap) or type("M", (), {"calls": 0})())
    monkeypatch.setattr(compare_modes.assistant, "run_question",
                        lambda *a, **k: {"status": "unsupported", "message": "stub", "trace": []})
    monkeypatch.setattr(compare_modes.sys, "argv", ["compare_modes.py", "--model"])
    compare_modes.main()
    out = capsys.readouterr().out
    assert out.count("Model: gpt-5.4, capped at 25 calls per run") == 1
    n = len(compare_modes.QUESTIONS)
    assert clients == [("test-key", "gpt-5.4")] * n and caps == [25] * n


def test_questions_up_to_5000_characters_are_accepted(make_client):
    c = make_client()
    h = login(c)
    long_q = (REF_Q + " ") * (5000 // (len(REF_Q) + 1))
    long_q = long_q + "x" * (5000 - len(long_q))
    assert len(long_q) == 5000
    assert c.post("/api/ask", headers=h, json={"question": long_q}).status_code == 200
    assert c.post("/api/ask", headers=h, json={"question": long_q + "x"}).status_code == 422
    assert c.get("/api/topic").json()["guardrails"]["max_question_chars"] == 5000


def test_clarification_round_trip(make_client):
    c = make_client()
    h = login(c)
    q = ask(c, h, "How much did we spend on drinking water in 2022?")
    assert q["status"] == "needs_clarification" and q["clarification_question"]
    assert q["chart"]["bars"] == [] and q["citations"] == []
    a = ask(c, h, "Obligations, fiscal year 2022", follow_up_to=q["report_id"])
    assert a["status"] == "answered" and [y["fiscal_year"] for y in a["years"]] == [2022]


def test_unsupported_question_has_no_chart(make_client):
    c = make_client()
    h = login(c)
    rep = ask(c, h, "What were outlays for this program in FY2023?")
    assert rep["status"] == "unsupported" and "outlays" in rep["unsupported_reason"]
    assert rep["years"] == [] and rep["chart"]["bars"] == []


def test_year_not_in_report_is_404(make_client):
    c = make_client()
    h = login(c)
    rid = ask(c, h, "DWSRF obligations in FY2022")["report_id"]
    assert c.get(f"/api/reports/{rid}/years/2023", headers=h).status_code == 404


def test_empty_question_is_rejected(make_client):
    c = make_client()
    assert c.post("/api/ask", headers=login(c), json={"question": ""}).status_code == 422


def test_browser_preflight_from_lovable_to_localhost_is_allowed(make_client):
    r = make_client().options("/api/ask", headers={
        "Origin": "https://example.lovable.app", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
        "Access-Control-Request-Private-Network": "true"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-private-network"] == "true"


def test_old_report_does_not_open_a_changed_extract(make_client, make_dataset):
    """A replacement transaction ID with the same amount must not pass as the cited row."""
    from tests.conftest import row
    original = make_dataset([row("ORIGINAL-KEY", "2022-03-01", "100.00")])
    c1 = make_client(dataset=original)
    h = login(c1)
    rid = ask(c1, h, "DWSRF obligations in FY2022")["report_id"]
    assert c1.get(f"/api/reports/{rid}/years/2022", headers=h).json()["rows"][0]["transaction_key"] == "ORIGINAL-KEY"

    replaced = make_dataset([row("REPLACEMENT-KEY", "2022-03-01", "100.00")])
    c2 = make_client(dataset=replaced)  # same SQLite file, new extract
    h2 = login(c2)
    detail = c2.get(f"/api/reports/{rid}/years/2022", headers=h2)
    assert detail.status_code == 409 and "Source extract changed" in detail.json()["detail"]
    assert c2.get(f"/api/reports/{rid}", headers=h2).json()["source_current"] is False


def test_a_model_timeout_falls_back_without_broadening_the_question(make_client):
    """Expansion plan section 4: the offline fallback must keep the state the question names."""
    def timeout(_messages):
        raise TimeoutError("simulated model timeout")

    c = make_client(scripts=[[timeout]])
    h = login(c)
    assert c.post("/api/invite", headers=h, json={"code": "test-invite"}).status_code == 200
    rep = ask(c, h, q="what were dwsrf obligations in ca in fy2023?")
    assert rep["mode"] == "offline" and "TimeoutError" in rep["mode_note"]
    assert rep["status"] == "unsupported" and rep["answer"] is None and rep["chart"]["bars"] == []
    assert "$" not in rep["unsupported_reason"]


import pytest  # noqa: E402


@pytest.mark.parametrize("q", ["WHAT WERE DWSRF OBLIGATIONS IN CA IN FY2023?",
                               "In ca what were DWSRF obligations for FY2023?",
                               "DWSRF obligations in wa in FY2023?"])
def test_timeouts_never_turn_a_state_question_into_a_national_answer(make_client, q):
    """A model timeout falls back to the offline reader, which keeps the state or asks; never national."""
    def timeout(_messages):
        raise TimeoutError("simulated model timeout")

    c = make_client(scripts=[[timeout]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q=q)
    assert rep["mode"] == "offline" and rep["status"] == "unsupported"
    assert rep["answer"] is None and rep["chart"]["bars"] == [] and "$" not in rep["unsupported_reason"]
    assert not [t for t in rep["trace"] if t["step"] == "tool_call"]


def test_the_national_question_in_capitals_is_still_answered(make_client):
    c = make_client(key="")
    rep = ask(c, login(c), q="WHAT WERE DWSRF OBLIGATIONS IN FY2023?")
    assert rep["status"] == "answered" and "$5,733,901,617.00 in FY2023" in rep["answer"]


def test_a_model_claim_never_reaches_the_refusal_or_trace(make_client):
    """The model's filter list is closed codes only."""
    claim = "California received the most funding at $9,999."
    c = make_client(scripts=[[interp(fiscal_years=[2023], unsupported_filters=[claim])]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q="DWSRF obligations in FY2023 by county?")
    assert rep["status"] == "unsupported" and "breakdown: county" in rep["unsupported_reason"]
    body = str(rep)
    assert claim not in body and "9,999" not in body


@pytest.mark.parametrize("q", ["DWSRF obligations to the Navajo Nation in FY2023?", "DWSRF obligations Jan. of FY2023?",
                               "DWSRF obligations by award in FY2023?"])
def test_timeouts_never_answer_an_unrecognised_qualifier_nationally(make_client, q):
    """A qualifier the reader cannot apply is clarified, never dropped for the national total."""
    def timeout(_messages):
        raise TimeoutError("simulated model timeout")

    c = make_client(scripts=[[timeout]])
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q=q)
    assert rep["mode"] == "offline" and rep["status"] in ("unsupported", "needs_clarification")
    assert rep["answer"] is None and rep["chart"]["bars"] == [] and "$" not in str(rep.get("unsupported_reason"))
    assert not [t for t in rep["trace"] if t["step"] == "tool_call"]


def test_unvalidated_tool_arguments_never_reach_the_trace(make_client):
    """Tool arguments that fail validation are not copied into the saved trace."""
    import json
    claim = "Obligations were $9,999,999 according to EPA."
    noted = {"content": None, "tool_calls": [{"id": "c1", "name": "get_fiscal_year_totals",
                                               "arguments": json.dumps({"fiscal_years": [2023], "note": claim})}]}
    unknown = {"content": None, "tool_calls": [{"id": "c2", "name": claim, "arguments": json.dumps({"fiscal_years": [2023]})}]}
    good = {"content": None, "tool_calls": [{"id": "c3", "name": "get_fiscal_year_totals",
                                              "arguments": json.dumps({"fiscal_years": [2023]})}]}
    c = make_client(scripts=[[interp(fiscal_years=[2023]), noted, unknown, good, final("DONE")]], cap=5)
    h = login(c)
    c.post("/api/invite", headers=h, json={"code": "test-invite"})
    rep = ask(c, h, q="DWSRF obligations in FY2023?")
    reopened = c.get(f"/api/reports/{rep['report_id']}", headers=h).json()
    for body in (rep, reopened):
        assert claim not in json.dumps(body) and "9,999,999" not in json.dumps(body)
    calls = [t for t in rep["trace"] if t["step"] == "tool_call"]
    assert [t["arguments"] for t in calls] == ["rejected: not the tool's exact arguments"] * 2 + [{"fiscal_years": [2023]}]
    assert calls[1]["tool"] == "unknown tool" and "error" in calls[0]["result"]
    assert rep["status"] == "answered" and rep["evidence_by"] == "model" and "$5,733,901,617.00" in rep["answer"]


@pytest.mark.parametrize("env,expected", [({"OPENAI_MODEL": "", "MAX_MODEL_CALLS_PER_RUN": ""}, ("gpt-5.4", 25)),
                                          ({"OPENAI_MODEL": "gpt-5.4-mini", "MAX_MODEL_CALLS_PER_RUN": "4"}, ("gpt-5.4-mini", 4))])
def test_the_optional_live_checks_use_the_apps_settings(monkeypatch, env, expected):
    """The live checks' bodies run offline here with a fake client."""
    from tests import test_live
    from tests.conftest import FakeModel, interp, tool_call
    no_local_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    made = []

    def fake_client(key, model_name):
        fake = FakeModel([interp(), tool_call()], moderation={"flagged": False, "categories": []})
        made.append((key, model_name, fake))
        return fake
    monkeypatch.setattr(test_live.assistant, "OpenAIClient", fake_client)
    caps = []
    real_capped = test_live.assistant.CappedModel
    monkeypatch.setattr(test_live.assistant, "CappedModel", lambda c, cap: caps.append(cap) or real_capped(c, cap))
    test_live.test_moderation_endpoint_answers_with_an_explicit_result()
    test_live.test_reference_question_with_real_model()
    assert [(k, m) for k, m, _ in made] == [("test-key", expected[0])] * 2 and caps == [expected[1]]
