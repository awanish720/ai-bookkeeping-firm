"""Second opinion: the main model re-reads low-confidence bills, only when it is healthy."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent import llm
from agent import run as agent_run
from tests.test_llm import FakeClient, api_error
from tests.test_second_look import NullTrace
from tests.test_validate import TRUTH, truth_to_bill
from tools.extract import ExtractionResult


def bill(confidence, unclear=()):
    b = truth_to_bill(json.loads(TRUTH[0].read_text()))
    b.confidence, b.unclear_fields = confidence, list(unclear)
    return b


def opine(first, retry, monkeypatch):
    calls = []
    def fake(path, cache_dir=None, enhanced=False, main_only=False, cache_only=False):
        calls.append(main_only)
        if isinstance(retry, Exception):
            raise retry
        return ExtractionResult(retry, "main-model", 1.0)
    monkeypatch.setattr(agent_run, "extract_bill_cached", fake)
    out = agent_run.second_opinion(SimpleNamespace(name="B1.png"), ExtractionResult(first, "lite", 1.0),
                                   NullTrace(), threading.Event())
    return out, calls


def test_a_more_confident_main_model_reading_replaces_a_low_confidence_one(monkeypatch):
    (result, tried, kept, unavailable), calls = opine(bill(0.5), bill(0.95), monkeypatch)
    assert tried and kept and not unavailable and calls == [True]     # asked for the MAIN model only
    assert result.model == "main-model" and result.bill.confidence == 0.95


def test_a_less_or_equally_confident_second_opinion_is_not_kept(monkeypatch):
    for retry_conf in (0.4, 0.5):
        (result, tried, kept, _), _ = opine(bill(0.5), bill(retry_conf), monkeypatch)
        assert tried and not kept and result.model == "lite"


def test_unreadable_fields_also_count_as_low_confidence(monkeypatch):
    (_, tried, _, _), calls = opine(bill(0.99, unclear=["date"]), bill(0.99), monkeypatch)
    assert tried and calls == [True]


def test_confident_bills_cost_no_second_opinion(monkeypatch):
    (_, tried, _, _), calls = opine(bill(0.97), bill(0.99), monkeypatch)
    assert not tried and calls == []


def test_when_the_main_model_is_unhealthy_nothing_is_faked(monkeypatch):
    (result, tried, kept, unavailable), _ = opine(bill(0.5), llm.MainModelUnavailable("down"), monkeypatch)
    assert unavailable and not tried and not kept and result.bill.confidence == 0.5


# ---- the llm layer: main_only never falls back, and respects the failure cooldown

@pytest.fixture
def two_models(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "main-model")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "backup-model")
    yield
    llm.set_client(None)


def test_main_only_uses_only_the_main_model(two_models):
    fake = FakeClient({"main-model": "from main", "backup-model": "from backup"})
    llm.set_client(fake)
    assert llm.generate("x", main_only=True).model == "main-model" and fake.calls == ["main-model"]


def test_main_only_never_falls_back_and_opens_the_cooldown(two_models):
    fake = FakeClient({"main-model": api_error(503), "backup-model": "from backup"})
    llm.set_client(fake)
    with pytest.raises(llm.MainModelUnavailable):
        llm.generate("x", main_only=True)
    assert fake.calls == ["main-model"]                 # the backup was NOT used for a second opinion
    with pytest.raises(llm.MainModelUnavailable):
        llm.generate("x", main_only=True)               # still cooling down: not even attempted
    assert fake.calls == ["main-model"]
    assert llm.generate("x").model == "backup-model"    # a normal read still works via the fallback
