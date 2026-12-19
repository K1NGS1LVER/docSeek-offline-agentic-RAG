"""Opt-in live Ollama answer-quality eval.

Skipped unless DOCSEEK_LIVE_EVALS=1 and local Ollama plus the required models
are available. See live_eval.py for usage and optional env vars.
"""
import os

import pytest

import live_eval

LIVE_ENABLED = os.environ.get("DOCSEEK_LIVE_EVALS", "").lower() in ("1", "true", "yes")


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="opt-in live eval: set DOCSEEK_LIVE_EVALS=1 (needs local Ollama and models)",
)
def test_live_answer_quality():
    try:
        report = live_eval.run_live_eval()
    except live_eval.LiveEvalUnavailable as e:
        pytest.skip(str(e))
    live_eval.print_report(report)
    assert report["passed"], (
        f"{report['passed_count']}/{report['total']} golden QA cases passed"
    )
