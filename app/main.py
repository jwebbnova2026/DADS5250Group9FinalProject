"""FastAPI backend. Start with:  uvicorn app.main:create_app --factory --port 8000

Endpoints are described for the frontend in docs/API_FOR_LOVABLE.md.
Interactive docs: http://localhost:8000/docs
"""

from __future__ import annotations

import os
import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from contextlib import asynccontextmanager

from govtools.http import RecordedTransport, Transport
from govtools.tools import DirectTools, FallbackTools, Tools

from . import assistant, data, explain, guardrails, live
from .store import Store

ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Settings:
    openai_api_key: str = ""
    openai_model: str = "gpt-5.4"
    demo_accounts: dict[str, str] = field(default_factory=dict)
    invite_code: str = ""
    max_model_calls_per_run: int = 25
    model_runs_per_day: int | None = None  # None: no daily limit; 0 switches the model off
    live_sources: bool = True  # kill switch for the government API tools (LIVE_SOURCES=off)
    govtools_mcp: bool = True  # call the tools through our MCP server (GOVTOOLS_MCP=off: import them directly)
    max_tool_calls_per_run: int = 6
    govtools_replay: str = ""  # GOVTOOLS_REPLAY=<folder>: recorded USAspending responses only, never the network
    allowed_origins: list[str] = field(default_factory=lambda: ["*"])
    db_path: str = "var/app.db"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(ROOT / ".env")
        accounts = {}
        for pair in os.getenv("DEMO_ACCOUNTS", "").split(","):
            if ":" in pair:
                u, p = pair.strip().split(":", 1)
                accounts[u] = p
        db = os.getenv("DB_PATH", "var/app.db")
        return cls(
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_model=(os.getenv("OPENAI_MODEL", "").strip() or "gpt-5.4"),
            demo_accounts=accounts,
            invite_code=os.getenv("INVITE_CODE", "").strip(),
            max_model_calls_per_run=int(os.getenv("MAX_MODEL_CALLS_PER_RUN", "").strip() or "25"),
            model_runs_per_day=_optional_int(os.getenv("MODEL_RUNS_PER_DAY", "")),
            live_sources=os.getenv("LIVE_SOURCES", "on").strip().lower() not in ("off", "0", "false", "no"),
            govtools_mcp=os.getenv("GOVTOOLS_MCP", "on").strip().lower() not in ("off", "0", "false", "no"),
            max_tool_calls_per_run=int(os.getenv("MAX_TOOL_CALLS_PER_RUN", "6")),
            govtools_replay=os.getenv("GOVTOOLS_REPLAY", "").strip(),
            allowed_origins=[o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()],
            db_path=db if Path(db).is_absolute() else str(ROOT / db),
        )


def _optional_int(raw: str) -> int | None:
    """An optional limit: unset or empty means no limit."""
    raw = raw.strip()
    return int(raw) if raw else None


MAX_QUESTION_CHARS = 5000

# explain_report_id: bounded phrases about the reader, the style or the meaning of a term, which never change
# the figures (Astra review of grounded explanations, finding 5). Each is removed alone, never the rest of the
# question, so a data change written after one ("for a beginner using outlays instead") is still read
# (re-review, finding 2). A request to define outlays is not a request to use them.
_TERM = r"(?:an? |the )?(?:obligations?|outlays?|commitments?|payments?|fiscal years?|state revolving funds?|allotments?|srfs?)"
DEFINITION = re.compile(
    rf"\bwhat {_TERM} (?:is|are|means?)\b|\bwhat (?:is|are) {_TERM}(?=[\s?.!,]|$)|\b(?:the )?difference between {_TERM} "
    rf"and {_TERM}\b|\bdefine {_TERM}\b|\bmeaning of {_TERM}\b", re.I)
AUDIENCE_OR_STYLE = re.compile(
    r"\b(?:to|for) (?:me|us|someone|somebody|anyone|a person|people|a reader|readers|a beginner|beginners|"
    r"a non-?expert|non-?experts|a layperson|laypeople|the public|a general audience|a student|students|a child|kids|"
    r"a journalist|a reporter|my (?:class|students|team|boss|manager|readers|audience|kids|family|friends?|colleagues?))"
    r"(?: who (?:doesn't |does not |don't |do not |isn't |is not |aren't |are not )?(?:knows?|understands?|follows?)"
    r"(?: (?:anything )?(?:about )?(?:federal )?(?:budgeting|budgets|finance))?)?\b"
    r"|\bin (?:plain|simple|everyday|simpler) (?:english|language|terms|words)\b|\bsimply\b|\bbriefly\b"
    r"|\bin (?:more|greater|less|full|fuller|further) detail\b|\bin (?:less|non-?) ?technical (?:english|language|terms|words)\b"
    r"|\bin (?:fewer|other|different) words\b|\bmore (?:simply|clearly|plainly)\b|\bstep by step\b", re.I)


def without_style(question: str) -> str:
    """The request without its bounded wording about a term, the reader or the style. The scope and premise
    checks read this (Astra review 5); moderation and the model receive the request as asked."""
    straight = question.translate(str.maketrans({"\u2018": "'", "\u2019": "'"}))
    return AUDIENCE_OR_STYLE.sub(" ", DEFINITION.sub(" ", straight))


NATIONWIDE = re.compile(r"\b(nationwide|national|nationally|across the country|whole country|all states|u\.?s\. total)\b")
SEPARATE = re.compile(r"\b(separately|separate|each state|state by state|individually|apart)\b")


class LoginIn(BaseModel):
    username: str
    password: str


class InviteIn(BaseModel):
    code: str


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    follow_up_to: str | None = Field(default=None, description="report_id of a clarification this question answers")
    use_model: bool = Field(default=True, description="false forces the free offline interpreter")
    explain_report_id: str | None = Field(
        default=None, description="report_id of an answered report of this account to explain (a new report is saved)")

    @field_validator("question")
    @classmethod
    def cleaned(cls, v: str) -> str:
        """Input guardrail 1: control and invisible characters removed (app/guardrails.py)."""
        v = guardrails.clean_question(v)
        if not v:
            raise ValueError("the question is empty once control and invisible characters are removed")
        return v


def build_report(question: str, result: dict, ds: data.Dataset, mode: str, mode_note: str) -> dict:
    years = []
    for n, fy in enumerate(result["years"], start=1):
        s = data.year_summary(ds, fy)
        years.append({
            "fiscal_year": fy, "label": f"FY{fy}",
            "total": str(s["total"]), "total_display": data.money(s["total"]),
            "row_count": s["row_count"], "negative_rows": s["negative_rows"],
            "negative_total": str(s["negative_total"]),
            "verified": s["verified"], "verification_note": s["verification_note"],
            "problems": s["problems"], "citation_id": n,
        })
    src = ds.source
    return {
        "report_kind": "extract",
        "question": question,
        "combined_question": result.get("combined_question", question),
        "follows_up": None,
        "status": result["status"],  # answered | needs_clarification | unsupported
        "answer": result.get("answer"),
        "clarification_question": result["message"] if result["status"] == "needs_clarification" else None,
        "unsupported_reason": result["message"] if result["status"] == "unsupported" else None,
        "mode": mode, "mode_note": mode_note,
        "years": years,
        "chart": {"type": "bar", "x_label": "Fiscal year", "y_label": "Obligations (USD)",
                  "bars": [{"label": y["label"], "fiscal_year": y["fiscal_year"], "value": float(y["total"]),
                            "total": y["total"], "verified": y["verified"]} for y in years]},
        "citations": [{
            "id": y["citation_id"], "fiscal_year": y["fiscal_year"],
            "text": (f"USAspending.gov prime assistance transactions, Assistance Listing "
                     f"{src.get('assistance_listing')}, action dates {y['fiscal_year'] - 1}-10-01 to "
                     f"{y['fiscal_year']}-09-30, retrieved {src.get('retrieved_at_utc', '')[:10]}; "
                     f"{y['row_count']} transactions."),
            "detail_path": f"/api/reports/{{report_id}}/years/{y['fiscal_year']}",
        } for y in years],
        "source": source_info(ds),
        "trace": result["trace"],
        "model_calls": result["model_calls"],
        "evidence_by": result.get("evidence_by"),  # "model" = the model's own tool calls retrieved every year
        "tool_fallback": result.get("tool_fallback", False),
    }


def is_extract(report: dict) -> bool:
    """Reports saved before report_kind existed are extract reports."""
    return report.get("report_kind", "extract") == "extract"


def source_info(ds: data.Dataset) -> dict:
    src, v = ds.source, ds.verification or {}
    return {
        "publisher": src.get("publisher"), "program": src.get("program"),
        "assistance_listing": src.get("assistance_listing"), "awarding_agency": src.get("awarding_agency"),
        "retrieved_at_utc": src.get("retrieved_at_utc"), "coverage_start": src.get("coverage_start"),
        "coverage_end": src.get("coverage_end"), "fiscal_years": list(ds.coverage_years),
        "api_endpoint": src.get("api_endpoint"), "api_request": src.get("api_request"),
        "download_file_url": src.get("download_file_url"), "extract_file": src.get("extract_file"),
        "extract_sha256": ds.extract_sha256,
        "independent_check": {"checked_at_utc": v.get("checked_at_utc"), "method": v.get("method"),
                              "all_match": v.get("all_match"),
                              "matches_loaded_file": v.get("extract_sha256") == ds.extract_sha256} if v else None,
    }


def replay_folder(settings: Settings) -> Path | None:
    """The GOVTOOLS_REPLAY folder, resolved once (relative paths are from the repository root)."""
    if not settings.govtools_replay:
        return None
    folder = Path(settings.govtools_replay)
    folder = (folder if folder.is_absolute() else ROOT / folder).resolve()
    if not (folder / "index.json").is_file():
        raise RuntimeError(f"GOVTOOLS_REPLAY={settings.govtools_replay} has no index.json; "
                           "the app will not fall back to the network")
    return folder


def create_app(settings: Settings | None = None, dataset: data.Dataset | None = None,
               model_factory: Callable[[Settings], assistant.ModelClient] | None = None,
               transport: Transport | None = None, tools: Tools | None = None) -> FastAPI:
    """transport: how govtools reaches USAspending (default: the network); tests pass recorded responses,
    and then the tools are called directly. tools: a ready tools object (tests pass an in-process MCP server).
    By default the tools run in our MCP server (python -m govtools.mcp_server), with the direct path as fallback.
    settings.govtools_replay names a folder of recorded responses: the MCP server and the direct fallback
    both replay it, and a missing folder stops startup rather than switching to the network."""
    settings = settings or Settings.from_env()
    guardrails.configure_logging()  # refusals are logged at INFO under the plain uvicorn start
    ds = dataset or data.default_dataset()
    replay = replay_folder(settings) if settings.live_sources else None
    replay_transport = RecordedTransport(replay) if replay is not None and transport is None else None
    if not settings.live_sources:
        tools = None
    elif tools is None and settings.govtools_mcp and transport is None:
        from govtools.mcp_client import McpTools, stdio_server  # imported only when MCP is used
        tools = FallbackTools(McpTools(stdio_server(replay=replay)), DirectTools(replay_transport))
    elif tools is None:
        tools = DirectTools(transport or replay_transport)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if tools is not None:
            tools.close()  # stops the MCP server subprocess, if one was started
    store = Store(settings.db_path, settings.demo_accounts)
    model_factory = model_factory or (lambda s: assistant.OpenAIClient(s.openai_api_key, s.openai_model))

    app = FastAPI(title="Government spending research assistant (DADS5250 demo)", version="2.0", lifespan=lifespan)
    # allow_private_network lets a page served from https://*.lovable.app call this API on
    # localhost in Chrome (Private Network Access preflight). Auth is a bearer token, not cookies.
    app.add_middleware(CORSMiddleware, allow_origins=settings.allowed_origins, allow_methods=["*"],
                       allow_headers=["*"], allow_private_network=True,
                       expose_headers=["Retry-After"])  # so the browser lets Lovable read a 429's wait

    def current_user(authorization: str = Header(default="")) -> dict:
        token = authorization.removeprefix("Bearer ").strip()
        user = store.user_for_token(token) if token else None
        if not user:
            raise HTTPException(401, "Sign in first (Authorization: Bearer <token>).")
        user["token"] = token
        return user

    @app.get("/", include_in_schema=False)
    def smoke_page():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/api/health")
    def health():
        return {"ok": True, "rows_loaded": len(ds.rows), "model_configured": bool(settings.openai_api_key)}

    attempts = guardrails.AttemptLimiter()  # failed sign-in and invite attempts (section 10, cost)

    def check_attempts(key: tuple) -> None:
        wait = attempts.blocked_for(key)
        if wait:
            guardrails.refused("attempt_limit", f"{key[0]} blocked for {wait} s", key[1])
            raise HTTPException(429, f"Too many failed attempts. Try again in {(wait + 59) // 60} minute(s).",
                                headers={"Retry-After": str(wait)})

    @app.post("/api/login")
    def login(body: LoginIn, request: Request):
        key = ("login", body.username.strip().lower(), request.client.host if request.client else "")
        check_attempts(key)
        token = store.login(body.username, body.password)
        if not token:
            attempts.fail(key)
            raise HTTPException(401, "Unknown username or wrong password.")
        attempts.succeed(key)
        user = store.user_for_token(token)
        return {"token": token, "username": user["username"], "invited": user["invited"]}

    @app.post("/api/logout")
    def logout(user: dict = Depends(current_user)):
        store.logout(user["token"])
        return {"ok": True}

    @app.get("/api/me")
    def me(user: dict = Depends(current_user)):
        return {"username": user["username"], "invited": user["invited"],
                "model_configured": bool(settings.openai_api_key),
                "model_runs_left_today": (None if settings.model_runs_per_day is None
                                          else max(0, settings.model_runs_per_day - store.model_runs_today())),
                "max_model_calls_per_run": settings.max_model_calls_per_run}

    @app.post("/api/invite")
    def redeem_invite(body: InviteIn, user: dict = Depends(current_user)):
        key = ("invite", user["username"])
        check_attempts(key)
        if not settings.invite_code or body.code.strip() != settings.invite_code:
            attempts.fail(key)
            raise HTTPException(403, "That invite code is not valid.")
        attempts.succeed(key)
        store.mark_invited(user["username"])
        return {"invited": True}

    @app.get("/api/topic")
    def topic():
        return {"name": assistant.TOPIC_NAME, "reference_question":
                "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?",
                "source": source_info(ds),
                "live_sources": {"enabled": tools is not None, "replay": tools is not None and replay is not None,
                                 "via": None if tools is None else ("mcp" if isinstance(tools, FallbackTools) else "direct"), "programs": dict(live.KNOWN_PROGRAMS),
                                 "first_fiscal_year": assistant.FIRST_LIVE_FY,
                                 "last_fiscal_year": assistant.last_complete_fy(),
                                 "max_requests_per_question": settings.max_tool_calls_per_run},
                "guardrails": {"max_question_chars": MAX_QUESTION_CHARS, "topic_gate": True,
                               "moderation": bool(settings.openai_api_key),
                               "failed_attempts_per_15_minutes": attempts.limit}}

    def pick_mode(body: AskIn, user: dict, model_text: str) -> tuple[str, str, object, list[dict]]:
        """(mode, note, model client or None, guardrail steps). A flagged moderation step is the last step."""
        steps: list[dict] = []  # guardrail steps, placed before the run's own trace
        client = None
        if not body.use_model:
            mode, note = "offline", "Offline interpreter requested."
        elif not settings.openai_api_key:
            mode, note = "offline", "No OPENAI_API_KEY is set on the backend, so the free offline interpreter answered."
        elif not user["invited"]:
            mode, note = "offline", "This account has not redeemed an invite, so the free offline interpreter answered."
        elif (settings.model_runs_per_day is not None  # checked before anything goes to OpenAI
              and store.model_runs_today() >= settings.model_runs_per_day):
            mode, note = "offline", (f"The project's daily limit of {settings.model_runs_per_day} model runs is used up, "
                                     "so the free offline interpreter answered.")
        else:
            # Input guardrail 3: moderation of exactly the text the model would receive (for a reply to a
            # clarification, the whole exchange), before the model sees it or a model run is spent.
            step, client = guardrails.moderate(lambda: model_factory(settings), model_text)
            steps.append(step)
            if step.get("flagged"):
                return "offline", "", None, steps
            if "error" in step:
                mode, note = "offline", "The content check was unavailable or inconclusive, so the free offline interpreter answered."
            elif not store.take_model_run(settings.model_runs_per_day):
                mode, note = "offline", (f"The project's daily limit of {settings.model_runs_per_day} model runs is used up, "
                                         "so the free offline interpreter answered.")
            else:
                mode, note = "model", f"Answered with {settings.openai_model}, capped at {settings.max_model_calls_per_run} calls."
        return mode, note, client, steps

    @app.post("/api/ask")
    def ask(body: AskIn, user: dict = Depends(current_user)):
        if body.explain_report_id and body.follow_up_to:
            raise HTTPException(400, "Send either follow_up_to or explain_report_id, not both.")
        selected = None
        if body.explain_report_id:
            selected = store.get_report(body.explain_report_id, user["username"])
            if not selected:
                raise HTTPException(404, "No such report for this account.")
        prior_q = prior_c = ""
        if body.follow_up_to:
            prior = store.get_report(body.follow_up_to, user["username"])
            if not prior:
                raise HTTPException(404, "No such report for this account.")
            if prior.get("status") == "needs_clarification":  # only a reply to a clarification is read with it
                prior_q = prior.get("combined_question") or prior["question"]
                prior_c = prior.get("clarification_question") or ""

        def refuse(check: str, reason: str, steps: list, shown_question: str, mode: str, note: str) -> dict:
            """A code-written refusal: no figures, no tools; saved (and logged) like any other answer."""
            guardrails.refused(check, reason, user["username"])
            result = {"status": "unsupported", "message": reason, "years": [], "answer": None,
                      "combined_question": shown_question, "trace": steps, "model_calls": 0}
            report = build_report(shown_question, result, ds, mode, note)
            report["follows_up"] = body.follow_up_to
            report["source_current"] = True
            store.save_report(user["username"], report)
            return report

        if selected is not None:
            return explain_selected(selected, body, user, refuse)

        # Input guardrail 2: the topic gate, before the model or the daily budget is used.
        if not guardrails.on_topic(f"{prior_q} {body.question}"):
            return refuse("topic_gate", guardrails.TOPIC_REFUSAL,
                          [{"step": "guardrail", "check": "topic_gate", "by": "code", "result": "refused"}],
                          body.question, "offline", "Refused by the topic gate before any model call.")

        mode, note, client, steps = pick_mode(body, user, assistant.model_message(body.question, prior_q, prior_c))
        if steps and steps[-1].get("flagged"):
            return refuse("moderation", guardrails.MODERATION_REFUSAL, steps, guardrails.WITHHELD,
                          "offline", "Declined by the content check before any model call.")
        model = assistant.CappedModel(client, settings.max_model_calls_per_run) if mode == "model" else None

        def run(m):
            result = assistant.run_question(body.question, ds, m, prior_q, prior_c,
                                            tools=tools, max_tool_calls=settings.max_tool_calls_per_run)
            result["trace"] = steps + result["trace"]
            return result
        try:
            result = run(model)
        except Exception as e:  # network or provider failure: answer offline rather than fail the demo
            if model is None:
                raise
            note = f"Model call failed ({type(e).__name__}); the free offline interpreter answered instead."
            mode, result = "offline", run(None)
        explain_text = assistant.model_message(body.question, prior_q, prior_c)  # the moderated text

        if result.get("route") == "live":  # figures from the government tools: the live report shape
            if result["status"] == "answered":
                report, used = live.build_live_report(
                    body.question, result["plan"], result["evidence"], ds, mode=mode, mode_note=note,
                    trace=result["trace"], model_calls=result["model_calls"],
                    max_tool_calls=settings.max_tool_calls_per_run)
            else:  # a request failed: no figures, nothing to cite
                report, used = live.failed_live_report(
                    body.question, result["plan"], result["message"], mode=mode, mode_note=note,
                    trace=result["trace"], model_calls=result["model_calls"],
                    tool_calls=sum(t["step"] == "tool_call" for t in result["trace"]),
                    max_tool_calls=settings.max_tool_calls_per_run), []
            report["combined_question"] = result["combined_question"]
            report["follows_up"] = body.follow_up_to
            add_explanation(report, result.get("request_type"), explain_text, model if mode == "model" else None,
                            [body.question, prior_q])
            store.save_report(user["username"], report, used)
            return report

        if result.get("tool_fallback"):
            note += " The model did not retrieve every year's totals with its tool, so code retrieved them (tool fallback)."
        report = build_report(body.question, result, ds, mode, note)
        report["follows_up"] = body.follow_up_to
        report["source_current"] = True
        add_explanation(report, result.get("request_type"), explain_text, model if mode == "model" else None,
                            [body.question, prior_q])
        store.save_report(user["username"], report)
        return report

    def add_explanation(report: dict, request_type: str | None, request_text: str, model,
                        premise_texts: list[str]) -> None:
        """Grounded explanations: one shared step after the figures are validated and before saving.
        Only an answered "why" or "explain" request gets it; a lookup is unchanged. A failure keeps the report."""
        if request_type not in ("why", "explain") or report.get("status") != "answered":
            return
        used = report.get("tool_calls", 0) if not is_extract(report) else 0
        try:
            explanation, steps, requests = explain.explain(
                report, request_text, request_type, model, tools, settings.max_tool_calls_per_run - used,
                [without_style(t) if t else t for t in premise_texts])
        except Exception as e:  # never lose a validated report over its explanation
            report["explanation"] = {"request": request_type, "status": "fallback", "by": "code",
                                     "cause_supported": None, "paragraphs": [], "excerpts": [], "source_requests": 0,
                                     "note": f"The explanation step failed ({type(e).__name__}); the figures are unaffected."}
            report["trace"].append({"step": "explain", "by": "code", "status": "fallback", "error": type(e).__name__})
            return
        report["explanation"] = explanation
        report["trace"].extend(steps)
        if model is not None:
            report["model_calls"] = model.calls
        if not is_extract(report):
            report["tool_calls"] = used + requests

    def explain_selected(selected: dict, body: AskIn, user: dict, refuse) -> dict:
        """explain_report_id: explain the figures of an answered report as a new report. Nothing is re-fetched:
        the figures, citations and saved evidence are copied, and the explanation step runs on them."""
        rid = selected["report_id"]
        shown = f"{selected['question']} {body.question}"

        def no(check: str, reason: str) -> dict:
            return refuse(check, reason, [{"step": "explain", "by": "code", "report_id": rid, "result": "refused"}],
                          body.question, "offline", "Refused by code before any model call.")

        if not guardrails.on_topic(shown):
            return no("topic_gate", guardrails.TOPIC_REFUSAL)
        if assistant.find_request(body.question) == "outcome":
            return no("explain_outcome", assistant.OUTCOME_LIMIT)
        if selected.get("status") != "answered":
            return no("explain_unanswered", "Only an answered report can be explained. Ask the question again with "
                                            "the program, places and fiscal years.")
        if is_extract(selected) and selected["source"].get("extract_sha256") != ds.extract_sha256:
            return no("explain_stale", "The extract behind this report has changed since it was created, so it is no "
                                       "longer current. Ask the question again for a fresh report, then explain that.")
        changed = scope_change(selected, body.question)
        if changed:
            return no("explain_scope_changed", f"This request names {changed}, which the selected report does not "
                                               "cover. Ask it as a new question so the figures are retrieved first.")

        # Input guardrail 3 covers the whole user context: the selected report's question and this request.
        text = explain.request_message(selected["question"], body.question)
        mode, note, client, steps = pick_mode(body, user, text)
        if steps and steps[-1].get("flagged"):
            return refuse("moderation", guardrails.MODERATION_REFUSAL, steps, guardrails.WITHHELD,
                          "offline", "Declined by the content check before any model call.")
        if mode == "model":
            note = f"Explained with {settings.openai_model}, capped at {settings.max_model_calls_per_run} calls."
        model = assistant.CappedModel(client, settings.max_model_calls_per_run) if mode == "model" else None

        report = deepcopy(selected)
        for key in ("report_id", "created_at", "explanation"):
            report.pop(key, None)
        for c in report.get("citations", []):
            c["detail_path"] = c["detail_path"].replace(rid, "{report_id}")
        report.update(question=body.question, follows_up=None, explains_report=rid, mode=mode, mode_note=note,
                      model_calls=0, trace=steps + [{"step": "reopen", "by": "code", "report_id": rid,
                                                     "result": "figures and citations copied; nothing re-fetched"}])
        evidence = []
        if not is_extract(report):
            report["tool_calls"] = 0
            for c in report.get("citations", []):
                saved = store.get_evidence(rid, user["username"], c["citation_id"])
                if saved:
                    evidence.append(SimpleNamespace(**saved, sha256=saved["response_sha256"]))
        else:
            report["source_current"] = True
        request = "why" if assistant.find_request(body.question) == "why" else "explain"
        add_explanation(report, request, text, model, [body.question])  # the premise is the new request's alone
        store.save_report(user["username"], report, evidence)
        return report

    def scope_change(report: dict, question: str) -> str:
        """What the request names that the report does not cover ("" if nothing): then it is a new question.
        Bounded phrases about a term's meaning, the reader or the style ("what an obligation is", "to someone who
        doesn't know", "in plain English") are removed first, each on its own; every other word that could change
        the figures is compared with the report."""
        text = without_style(question)
        f = assistant.question_facts(text)
        low = text.lower()
        if is_extract(report):
            years, states, listing, basis = {y["fiscal_year"] for y in report["years"]}, set(), "66.468", "national"
            operation = "compare_years" if len(report["years"]) > 1 else "values"
        else:
            scopes = [live.Scope.model_validate(o["scope"]) for o in report.get("observations", [])]
            years = {s.period.fiscal_year for s in scopes}
            states = {st for s in scopes for st in s.geography.states}
            listing = scopes[0].program.assistance_listings[0] if scopes else ""
            basis = scopes[0].geography.basis if scopes else ""
            operation = (report.get("request_plan") or {}).get("operation", "")
        out = []
        if set(f["years"]) - years:
            out.append(", ".join(f"FY{y}" for y in sorted(set(f["years"]) - years)))
        if set(f["states"]) - states:
            out.append(", ".join(live.STATE_NAMES.get(st, st) for st in sorted(set(f["states"]) - states)))
        if f["ambiguous_places"]:
            out.append("a place that may be a state")
        if f["topic"] == "other" or (f["topic"] in assistant.LIVE_TOPICS and assistant.LIVE_TOPICS[f["topic"]] != listing):
            out.append("another program")
        if f["outlays"]:
            out.append("outlays")
        if f["calendar"]:
            out.append("calendar years")
        if f["basis"] != "unspecified" and f["basis"] != basis:
            out.append({"place_of_performance": "place of performance", "recipient_location": "recipient location",
                        "mixed": "two location bases"}[f["basis"]])
        if NATIONWIDE.search(low) and basis != "national":
            out.append("nationwide figures")
        stated = assistant.explicit_operation(low)
        if stated == "combined" and operation != "combined":
            out.append("a combined total")
        if operation == "combined" and SEPARATE.search(low):
            out.append("separate figures")
        if stated == "compare" and operation not in ("compare_places", "compare_years"):
            out.append("a comparison")
        explicit = [c for c, (pattern, _) in assistant.FILTERS.items() if pattern and re.search(pattern, low)]
        if explicit or f["quarters"] or f["months"] or assistant.unresolved_qualifiers(text):
            out.append("a filter, period or breakdown")
        return "; ".join(out)

    @app.get("/api/reports")
    def list_reports(user: dict = Depends(current_user)):
        return {"reports": store.list_reports(user["username"])}

    @app.get("/api/reports/{report_id}")
    def get_report(report_id: str, user: dict = Depends(current_user)):
        report = store.get_report(report_id, user["username"])
        if not report:
            raise HTTPException(404, "No such report for this account.")
        if is_extract(report):  # only extract reports depend on the local file
            report["source_current"] = report["source"].get("extract_sha256") == ds.extract_sha256
        return report

    @app.get("/api/reports/{report_id}/years/{fiscal_year}")
    def year_detail(report_id: str, fiscal_year: int, user: dict = Depends(current_user)):
        """Every transaction behind one bar, plus the check that they add up to it."""
        report = store.get_report(report_id, user["username"])
        if not report:
            raise HTTPException(404, "No such report for this account.")
        if not is_extract(report):
            raise HTTPException(404, "Live reports have no year detail; open citations[].detail_path instead.")
        if report["source"].get("extract_sha256") != ds.extract_sha256:
            # The rows behind an old answer are only those of the extract it was computed from.
            raise HTTPException(409, "Source extract changed since this report was created, so its transactions "
                                     "can no longer be shown. Ask the question again to answer from the current extract.")
        shown = next((y for y in report["years"] if y["fiscal_year"] == fiscal_year), None)
        if not shown:
            raise HTTPException(404, f"FY{fiscal_year} is not part of this report.")
        s = data.year_summary(ds, fiscal_year)
        rows = [data.public_row(r) for r in s["rows"]]
        rows_sum = sum((r["obligation"] for r in s["rows"]), data.Decimal("0")).quantize(data.CENT)
        return {
            "fiscal_year": fiscal_year, "label": f"FY{fiscal_year}",
            "reported_total": shown["total"], "reported_total_display": shown["total_display"],
            "rows_sum": str(rows_sum), "rows_sum_display": data.money(rows_sum),
            "reconciles": str(rows_sum) == shown["total"],
            "row_count": len(rows), "negative_rows": s["negative_rows"],
            "verified": s["verified"], "verification_note": s["verification_note"],
            "problems": s["problems"], "source": source_info(ds),
            "rows": rows,
        }

    @app.get("/api/reports/{report_id}/citations/{citation_id}")
    def citation_detail(report_id: str, citation_id: str, user: dict = Depends(current_user)):
        """The saved request behind one live citation. Reads SQLite only, never the network."""
        report = store.get_report(report_id, user["username"])
        if not report:
            raise HTTPException(404, "No such report for this account.")
        evidence = None if is_extract(report) else store.get_evidence(report_id, user["username"], citation_id)
        if not evidence:
            raise HTTPException(404, f"Citation {citation_id} is not part of this report.")
        return live.citation_detail(report, evidence)

    app.state.store, app.state.settings = store, settings
    return app

