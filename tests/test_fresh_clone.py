"""Things a fresh clone with no keys must get right (found by cloning the repo and following the README)."""
import json
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from agent import llm
from agent import run as agent_run
from tests.test_second_opinion import cached_reading
from tests.test_second_look import NullTrace
from tests.test_validate import CLIENT, MONTH, ROOT
from tools import verify_rates
from tools.extract import ExtractionResult


def test_the_env_example_placeholder_key_is_reported_as_missing_not_as_a_401(monkeypatch):
    monkeypatch.setenv("OLOSTEP_API_KEY", "paste-your-olostep-key-here")
    with pytest.raises(verify_rates.OlostepError, match="missing"):
        verify_rates.fetch_page("https://example.gov.in/x.pdf")


def test_with_no_ai_key_the_second_opinion_is_unavailable_not_tried(monkeypatch):
    def no_key(*a, **k):
        raise llm.LLMError("GEMINI_API_KEY is missing.")
    monkeypatch.setattr(agent_run, "extract_bill_cached", no_key)
    outcome = ExtractionResult(cached_reading("B009"), "lite", 1.0)
    out = agent_run.second_opinion(SimpleNamespace(name="B009.png"), outcome, NullTrace(), threading.Event(), CLIENT, MONTH)
    assert out[0] is outcome and out[1:] == (False, False, True)


def test_the_bundled_bills_run_end_to_end_from_the_cache_with_no_key(tmp_path):
    """README: `python -m agent.run --month 2026-11 --bills-dir demo/bills` works offline on any machine."""
    env = {"PATH": "/usr/bin:/bin", "GEMINI_API_KEY": "", "LEDGER_DB": str(tmp_path / "l.db"), "HOME": str(tmp_path)}
    done = subprocess.run([sys.executable, "-m", "agent.run", "--month", MONTH, "--bills-dir", "demo/bills",
                           "--no-second-opinion"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "posted: 47" in done.stdout and "read from cache: 60" in done.stdout
