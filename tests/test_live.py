"""Live checks. Excluded by default; run explicitly:  python -m pytest -m live -s

test_reference_question_with_real_model costs one paid model run (a few cents at most).
test_usaspending_still_matches calls the public USAspending API (free).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv

from app import assistant, data
from app.main import ROOT

pytestmark = pytest.mark.live
load_dotenv(ROOT / ".env")
REF_Q = "How much did the federal government obligate for the Drinking Water State Revolving Fund in FY2022 and FY2023?"


@pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="OPENAI_API_KEY not set in .env")
def test_reference_question_with_real_model():
    client = assistant.OpenAIClient(os.environ["OPENAI_API_KEY"], os.getenv("OPENAI_MODEL", "gpt-5-mini"))
    model = assistant.CappedModel(client, int(os.getenv("MAX_MODEL_CALLS_PER_RUN", "4")))
    r = assistant.run_question(REF_Q, data.default_dataset(), model)
    print("\nANSWER:", r["answer"], "\nTEMPLATE USED:", r["used_template"], "\nCALLS:", model.calls)
    for t in r["trace"]:
        print(" ", t)
    assert r["status"] == "answered" and r["years"] == [2022, 2023]
    assert "$3,139,360,952.00" in r["answer"] and "$5,733,901,617.00" in r["answer"]


def test_usaspending_still_matches():
    out = subprocess.run([sys.executable, str(Path(ROOT) / "scripts" / "verify_totals.py")],
                         capture_output=True, text=True, cwd=ROOT)
    print(out.stdout)
    assert out.returncode == 0
