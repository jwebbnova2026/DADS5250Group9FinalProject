"""Live checks. Excluded by default; run explicitly:  python -m pytest -m live -s

test_reference_question_with_real_model costs one paid model run (a few cents at most).
test_moderation_endpoint_answers_with_an_explicit_result calls OpenAI's moderation endpoint (free).
test_usaspending_still_matches calls the public USAspending API (free).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv

from app import assistant, data
from app.main import ROOT, Settings

pytestmark = pytest.mark.live
load_dotenv(ROOT / ".env")
REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"


def model_client() -> tuple["assistant.OpenAIClient", Settings]:
    """The OpenAI client and settings the app itself would use (blank values mean the defaults)."""
    s = Settings.from_env()
    return assistant.OpenAIClient(s.openai_api_key, s.openai_model), s


@pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="OPENAI_API_KEY not set in .env")
def test_moderation_endpoint_answers_with_an_explicit_result():
    """The input guardrail's real endpoint (free): a plain spending question is not flagged."""
    client, _ = model_client()
    result = client.moderate(REF_Q)
    print("\nMODERATION:", result)
    assert result["flagged"] is False and result["categories"] == []


@pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="OPENAI_API_KEY not set in .env")
def test_reference_question_with_real_model():
    client, s = model_client()
    model = assistant.CappedModel(client, s.max_model_calls_per_run)
    r = assistant.run_question(REF_Q, data.default_dataset(), model)
    print("\nANSWER:", r["answer"], "\nEVIDENCE BY:", r["evidence_by"], "\nCALLS:", model.calls)
    for t in r["trace"]:
        print(" ", t)
    assert r["status"] == "answered" and r["years"] == [2022, 2023]
    assert "$3,139,360,952.00" in r["answer"] and "$5,733,901,617.00" in r["answer"]
    # The tool-calling technique really happened: the model itself retrieved both years.
    model_years = {y for t in r["trace"]
                   if t["step"] == "tool_call" and t["by"] == "model" and t["tool"] == "get_fiscal_year_totals"
                   and "error" not in t["result"] for y in t["arguments"]["fiscal_years"]}
    assert model_years == {2022, 2023}
    assert r["tool_fallback"] is False and r["evidence_by"] == "model"


def test_usaspending_still_matches():
    out = subprocess.run([sys.executable, str(Path(ROOT) / "scripts" / "verify_totals.py")],
                         capture_output=True, text=True, cwd=ROOT)
    print(out.stdout)
    assert out.returncode == 0
