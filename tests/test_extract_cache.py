"""The extraction cache must reuse answers only when the image AND the prompt are unchanged."""
import json

import pytest
from PIL import Image

from tests.test_validate import TRUTH, truth_to_bill
from tools import extract


@pytest.fixture
def setup(tmp_path, monkeypatch):
    img = tmp_path / "B001.png"
    Image.new("RGB", (20, 20), "white").save(img)
    calls = []

    def fake_extract(path, enhanced=False, main_only=False, cache_only=False):
        calls.append(path.name)
        return extract.ExtractionResult(truth_to_bill(json.loads(TRUTH[0].read_text())), "test-model", 1.5)

    monkeypatch.setattr(extract, "extract_bill", fake_extract)
    return img, tmp_path / "cache", calls


def test_second_read_comes_from_the_cache(setup):
    img, cache, calls = setup
    first = extract.extract_bill_cached(img, cache)
    second = extract.extract_bill_cached(img, cache)
    assert calls == ["B001.png"] and not first.from_cache and second.from_cache
    assert second.bill == first.bill and second.model == "test-model"


def test_a_changed_image_is_read_again(setup):
    img, cache, calls = setup
    extract.extract_bill_cached(img, cache)
    Image.new("RGB", (20, 20), "black").save(img)
    extract.extract_bill_cached(img, cache)
    assert calls == ["B001.png", "B001.png"]


def test_a_changed_prompt_invalidates_the_cache(setup, monkeypatch):
    img, cache, calls = setup
    extract.extract_bill_cached(img, cache)
    monkeypatch.setattr(extract, "PROMPT_VERSION", "different-prompt")
    extract.extract_bill_cached(img, cache)
    assert len(calls) == 2


def test_failures_are_not_cached(setup, monkeypatch):
    img, cache, calls = setup
    def failing(path, enhanced=False, main_only=False, cache_only=False):
        raise extract.ExtractError("not a bill")
    monkeypatch.setattr(extract, "extract_bill", failing)
    with pytest.raises(extract.ExtractError):
        extract.extract_bill_cached(img, cache)
    assert not list(cache.glob("*.json")) if cache.exists() else True


def test_cache_only_mode_never_calls_the_ai_and_still_serves_cached_readings(setup):
    img, cache, calls = setup
    with pytest.raises(extract.CacheMiss):
        extract.extract_bill_cached(img, cache, cache_only=True)
    assert calls == []                                   # a miss did NOT fall through to the model
    extract.extract_bill_cached(img, cache)              # now it is cached
    assert extract.extract_bill_cached(img, cache, cache_only=True).from_cache
