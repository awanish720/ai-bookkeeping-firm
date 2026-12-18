"""The two extra bill layouts (thermal receipt, A4 tax invoice) and their per-layout eval."""
import json
import random

import pytest
from PIL import Image

from data import generate_layouts as gl
from data.generate_bills import make_planted_bills
from tests.test_validate import ROOT


@pytest.fixture(scope="module")
def subset():
    return gl.pick_subset(make_planted_bills())


def test_the_subset_has_every_data_error_and_the_originals_duplicates_copy(subset):
    ids = {b.bill_id for b in subset}
    assert len(subset) == gl.SUBSET_SIZE
    errors = [b for b in make_planted_bills() if b.error and b.error["type"] in ("wrong_total", "invalid_gstin", "old_rate", "duplicate")]
    assert len(errors) == 11 and all(b.bill_id in ids for b in errors)
    assert all(b.error["duplicate_of"] in ids for b in errors if b.error["type"] == "duplicate")
    assert not any(b.error and b.error["type"] in ("blurry", "rotated") for b in subset)


@pytest.mark.parametrize("layout,size_check", [("thermal", lambda w, h: w < 400 and h > 600),      # narrow and tall
                                               ("a4", lambda w, h: 1000 < w < 1300 and h > 1400)])  # a full page
def test_each_layout_renders_with_its_own_shape_and_is_deterministic(subset, layout, size_check):
    bill = subset[1]
    a = gl.RENDERERS[layout](bill, random.Random("x"))
    b = gl.RENDERERS[layout](bill, random.Random("x"))
    c = gl.RENDERERS[layout](bill, random.Random("y"))
    assert size_check(*a.size) and a.tobytes() == b.tobytes() and a.tobytes() != c.tobytes()   # noise is seeded


def test_the_committed_layout_images_cover_the_subset_without_touching_the_original_cache(subset):
    for layout, (prefix, ext) in gl.LAYOUTS.items():
        files = sorted((gl.OUT / layout).glob(f"*.{ext}"))
        assert [f.name for f in files] == [f"{prefix}{b.bill_id}.{ext}" for b in subset]
        Image.open(files[0]).verify()
        assert all(f.stem.startswith(prefix) for f in files)       # names can never equal an original B###.png cache key


def test_every_layout_bill_has_a_cached_reading_so_evals_run_offline(subset):
    for layout, (prefix, _) in gl.LAYOUTS.items():
        missing = [b.bill_id for b in subset if not (ROOT / "data" / "cache" / f"{prefix}{b.bill_id}.json").exists()]
        assert not missing, (layout, missing)


def test_the_layout_eval_scores_from_the_cache_without_calling_the_ai(tmp_path, monkeypatch):
    import sys
    from evals import run_layout_evals as rle
    from tools import extract
    monkeypatch.setattr(extract.llm, "generate", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AI calls")))
    ids = [b.bill_id for b in gl.pick_subset(make_planted_bills())]
    truths = {i: json.loads((ROOT / "data" / "truth" / f"{i}.json").read_text()) for i in ids}
    result = rle.score_layout("a4", ids, truths, 1, tmp_path, use_second_opinion=False, cache_only=True)
    m = result["metrics"]
    assert result["bills"] == 20 and m["data_errors_caught"] == "11/11" and m["failed"] == 0
    assert m["fields_final_pct"] >= 99
