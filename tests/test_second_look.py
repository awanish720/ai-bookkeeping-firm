"""The second look must fix genuine misreads without 'fixing' genuinely wrong bills."""
import io
import json
import threading
from types import SimpleNamespace

from PIL import Image

from agent import run as agent_run
from tests.test_validate import CLIENT, MONTH, TRUTH, truth_to_bill
from tools import extract
from tools.extract import ExtractionResult


class NullTrace:
    def log(self, *a, **k):
        pass


def bill_with(**changes):
    for p in TRUTH:
        t = json.loads(p.read_text())
        if t["planted_error"] is None and t["kind"] == "purchase":
            bill = truth_to_bill(t)
            for k, v in changes.items():
                setattr(bill, k, v)
            return bill


def flip_last(gstin):
    return gstin[:-1] + ("A" if gstin[-1] != "A" else "B")


def look(first_bill, retry_bill, monkeypatch):
    calls = []
    def fake(path, cache_dir=None, enhanced=False, main_only=False, cache_only=False):
        calls.append(enhanced)
        return ExtractionResult(retry_bill, "test", 1.0)
    monkeypatch.setattr(agent_run, "extract_bill_cached", fake)
    outcome = ExtractionResult(first_bill, "test", 1.0)
    result, tried, improved = agent_run.second_look(SimpleNamespace(name="B1.png"), outcome, CLIENT, MONTH,
                                                    NullTrace(), threading.Event())
    return result, tried, improved, calls


def test_a_genuine_misread_is_fixed_by_the_second_look(monkeypatch):
    good = bill_with()
    misread = bill_with(seller_gstin=flip_last(good.seller_gstin))      # first reading got a character wrong
    result, tried, improved, calls = look(misread, good, monkeypatch)
    assert tried and improved and calls == [True] and result.bill.seller_gstin == good.seller_gstin


def test_a_bill_that_really_has_a_bad_gstin_is_not_fixed(monkeypatch):
    bad = bill_with(seller_gstin=flip_last(bill_with().seller_gstin))   # printed wrong, so it reads the same again
    result, tried, improved, _ = look(bad, bad.model_copy(deep=True), monkeypatch)
    assert tried and not improved and result.bill.seller_gstin == bad.seller_gstin


def test_clean_bills_cost_no_second_read(monkeypatch):
    good = bill_with()
    result, tried, improved, calls = look(good, good, monkeypatch)
    assert not tried and calls == []


def test_a_bill_that_is_wrong_but_not_misread_is_left_for_the_validators(monkeypatch):
    wrong_total = bill_with(total=bill_with().total + 50)
    _, tried, _, calls = look(wrong_total, wrong_total, monkeypatch)
    assert not tried and calls == []                                   # total_mismatch is not a reading problem


def test_enhanced_copy_is_a_bigger_valid_png():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
    out = extract.enhance_image_bytes(buf.getvalue())
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (80, 60) and img.format == "PNG"
