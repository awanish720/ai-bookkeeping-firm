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


# ------------------------------------------------- the trigger: failed checks, not just confidence ----
# Version 1 asked for a second opinion only on low confidence / unclear fields. The reader said 95%+ on every
# bill, including the blurry ones it misread, so it never fired. These tests use the REAL misread from the run.

import pathlib

from tests.test_validate import CLIENT, MONTH
from tools.extract import ExtractedBill

CACHE = pathlib.Path(__file__).resolve().parent.parent / "data" / "cache"


def cached_reading(name):
    return ExtractedBill.model_validate(json.loads((CACHE / f"{name}.json").read_text())["bill"])


class RecordingTrace:
    def __init__(self):
        self.events = []

    def log(self, image, step, tool, inp, out, started, model=""):
        self.events.append({"image": image, "step": step, "input": inp, "output": out, "model": model})


def opine_with_checks(first, retry, monkeypatch, trace=None):
    def fake(path, cache_dir=None, enhanced=False, main_only=False, cache_only=False):
        return ExtractionResult(retry, "main-model", 1.0)
    monkeypatch.setattr(agent_run, "extract_bill_cached", fake)
    return agent_run.second_opinion(SimpleNamespace(name="B009.png"), ExtractionResult(first, "lite", 1.0),
                                    trace or NullTrace(), threading.Event(), CLIENT, MONTH)


def test_the_blurry_misread_bill_has_high_confidence_yet_must_trigger_a_second_opinion():
    blurry = cached_reading("B009")                  # blurry bill; read as year 2024 with a wrong seller GSTIN
    assert blurry.confidence >= 0.95 and not blurry.unclear_fields
    assert not agent_run.is_low_confidence(blurry)    # the OLD trigger says "all fine"  <- the bug
    reasons = agent_run.opinion_reasons(blurry, CLIENT, MONTH)
    assert reasons and any("checks failed" in r for r in reasons)     # the new trigger fires
    assert agent_run.opinion_reasons(blurry) == []    # (without the checks, there is still nothing: confidence alone is blind)


def test_a_blurry_bill_triggers_the_main_model_and_the_trace_says_why(monkeypatch):
    blurry, truth = cached_reading("B009"), None
    for p in TRUTH:
        t = json.loads(p.read_text())
        if t["image"] == "B009.png":
            truth = truth_to_bill(t)
    trace = RecordingTrace()
    (result, tried, kept, unavailable) = opine_with_checks(blurry, truth, monkeypatch, trace)
    assert tried and kept and not unavailable and result.model == "main-model"     # the correct reading wins
    [event] = trace.events
    assert event["step"] == "second_opinion" and event["image"] == "B009.png"
    assert "checks failed" in event["input"] and "gstin_seller_invalid" in event["input"]
    assert "kept the new reading" in event["output"]


def test_it_is_logged_in_the_trace_even_when_the_main_model_is_down(monkeypatch):
    def down(*a, **k):
        raise llm.MainModelUnavailable("down")
    monkeypatch.setattr(agent_run, "extract_bill_cached", down)
    trace = RecordingTrace()
    out = agent_run.second_opinion(SimpleNamespace(name="B009.png"), ExtractionResult(cached_reading("B009"), "lite", 1.0),
                                   trace, threading.Event(), CLIENT, MONTH)
    assert out[1:] == (False, False, True)
    assert trace.events and "not healthy" in trace.events[0]["output"] and "checks failed" in trace.events[0]["input"]


def test_a_clean_confident_bill_does_not_trigger_it(monkeypatch):
    clean = next(truth_to_bill(json.loads(p.read_text())) for p in TRUTH
                 if json.loads(p.read_text())["planted_error"] is None and json.loads(p.read_text())["kind"] == "purchase")
    assert agent_run.opinion_reasons(clean, CLIENT, MONTH) == []
    def boom(*a, **k):
        raise AssertionError("must not call the model")
    monkeypatch.setattr(agent_run, "extract_bill_cached", boom)
    assert agent_run.second_opinion(SimpleNamespace(name="x.png"), ExtractionResult(clean, "lite", 1.0),
                                    NullTrace(), threading.Event(), CLIENT, MONTH)[1] is False


def test_a_reading_with_fewer_failed_checks_wins_even_if_it_is_less_confident(monkeypatch):
    blurry = cached_reading("B009")
    better = [truth_to_bill(json.loads(p.read_text())) for p in TRUTH if json.loads(p.read_text())["image"] == "B009.png"][0]
    better.confidence = 0.60                              # self-reported confidence is not trusted
    result, tried, kept, _ = opine_with_checks(blurry, better, monkeypatch)
    assert kept and result.bill.confidence == 0.60
    worse_or_same = blurry.model_copy(deep=True)
    worse_or_same.confidence = 0.99                       # same failed checks, more confident: confidence breaks the tie
    result, _, kept, _ = opine_with_checks(blurry, worse_or_same, monkeypatch)
    assert kept


def test_the_full_run_asks_for_second_opinions_on_misread_bills(tmp_path, monkeypatch):
    """End to end through run(): the reader (faked, from the real cache) gives B009 its misread; the trace must
    show a second_opinion event for it."""
    bills = tmp_path / "bills"
    bills.mkdir()
    (bills / "B009.png").write_bytes(b"x")
    truth_b009 = [truth_to_bill(json.loads(p.read_text())) for p in TRUTH if json.loads(p.read_text())["image"] == "B009.png"][0]

    def fake(path, cache_dir=None, enhanced=False, main_only=False, cache_only=False):
        return ExtractionResult(truth_b009 if main_only else cached_reading("B009"), "main" if main_only else "lite", 0.0)
    monkeypatch.setattr(agent_run, "extract_bill_cached", fake)
    summary = agent_run.run(MONTH, bills, 1, db_path=tmp_path / "x.db", trace_dir=tmp_path / "t", use_second_look=False)
    assert summary["second_opinion"]["tried"] == 1 and summary["second_opinion"]["kept"] == 1
    events = [json.loads(l) for l in (tmp_path / "t" / f"{MONTH}.jsonl").read_text().splitlines()]
    assert [e["step"] for e in events if e["step"] == "second_opinion"] == ["second_opinion"]
    assert summary["counts"]["posted"] == 1 and summary["counts"]["flagged"] == 0     # and the corrected reading posts
