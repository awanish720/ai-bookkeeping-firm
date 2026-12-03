"""Reliability tests for agent/llm.py using a fake client (no network, no API key)."""
import httpx
import pytest
from google.genai import errors

from agent import llm


class FakeResponse:
    def __init__(self, text="ok"):
        self.text, self.parsed = text, None


class FakeClient:
    """Behaves like genai.Client: models.generate_content raises or returns per model name."""
    def __init__(self, behaviour):
        self.behaviour, self.calls = behaviour, []
        self.models = self

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        outcome = self.behaviour[model]
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)


def api_error(code, message="boom"):
    return errors.APIError(code, {"error": {"message": message, "status": "X"}})


@pytest.fixture(autouse=True)
def models(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "main-model")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "backup-model")
    yield
    llm.set_client(None)


def test_main_model_used_when_healthy():
    fake = FakeClient({"main-model": "hello"})
    llm.set_client(fake)
    result = llm.generate("hi")
    assert result.text == "hello" and result.model == "main-model" and fake.calls == ["main-model"]


def test_overload_switches_to_fallback_once():
    fake = FakeClient({"main-model": api_error(503), "backup-model": "from backup"})
    llm.set_client(fake)
    result = llm.generate("hi")
    assert result.model == "backup-model" and fake.calls == ["main-model", "backup-model"]


def test_both_models_overloaded_gives_friendly_error():
    llm.set_client(FakeClient({"main-model": api_error(503), "backup-model": api_error(429)}))
    with pytest.raises(llm.LLMError, match="busy"):
        llm.generate("hi")


def test_bad_request_does_not_switch_models():
    fake = FakeClient({"main-model": api_error(400), "backup-model": "never used"})
    llm.set_client(fake)
    with pytest.raises(llm.LLMError):
        llm.generate("hi")
    assert fake.calls == ["main-model"]


def test_no_internet_gives_friendly_error_not_a_crash():
    llm.set_client(FakeClient({"main-model": httpx.ConnectError("no route")}))
    with pytest.raises(llm.LLMError, match="internet"):
        llm.generate("hi")


def test_circuit_breaker_skips_sick_main_model_for_next_calls():
    fake = FakeClient({"main-model": api_error(503), "backup-model": "from backup"})
    llm.set_client(fake)
    llm.generate("one")      # main fails, fallback answers, breaker opens
    llm.generate("two")      # goes straight to the fallback
    assert fake.calls == ["main-model", "backup-model", "backup-model"]


def test_daily_quota_is_reported_as_quota_exhausted_so_runs_can_stop_cleanly():
    daily = "Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel-FreeTier"
    llm.set_client(FakeClient({"main-model": api_error(429, daily), "backup-model": api_error(429, daily)}))
    with pytest.raises(llm.QuotaExhausted):
        llm.generate("hi")


def test_per_minute_limit_is_just_busy_not_quota_exhausted():
    minute = "Quota exceeded for metric GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
    llm.set_client(FakeClient({"main-model": api_error(429, minute), "backup-model": api_error(429, minute)}))
    with pytest.raises(llm.LLMError) as exc:
        llm.generate("hi")
    assert not isinstance(exc.value, llm.QuotaExhausted)
