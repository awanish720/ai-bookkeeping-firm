"""Tests for the eval scoring itself: a measuring tool needs tests too."""
import json

from evals.run_evals import compare_fields
from tests.test_validate import TRUTH, truth_to_bill


def test_a_perfect_reading_scores_100_percent_even_though_truth_stores_money_as_text():
    truth = json.loads(TRUTH[0].read_text())
    ok, total, wrong = compare_fields(truth_to_bill(truth), truth)
    assert wrong == [] and ok == total


def test_each_wrong_field_is_counted_and_named():
    truth = json.loads(TRUTH[0].read_text())
    bill = truth_to_bill(truth)
    bill.total += 10
    bill.seller_gstin = bill.seller_gstin[:-1] + ("A" if bill.seller_gstin[-1] != "A" else "B")
    bill.lines[0].qty += 1
    ok, total, wrong = compare_fields(bill, truth)
    assert sorted(wrong) == ["line.qty", "seller_gstin", "total"] and ok == total - 3


def test_an_unreadable_bill_scores_zero_and_missing_or_extra_lines_are_errors():
    truth = json.loads(TRUTH[0].read_text())
    assert compare_fields(None, truth)[0] == 0
    bill = truth_to_bill(truth)
    bill.lines = bill.lines[:-1]
    assert compare_fields(bill, truth)[2] == ["line." + f for f in ("item_name", "qty", "rate", "gst_rate", "amount")]
    bill = truth_to_bill(truth)
    bill.lines.append(bill.lines[0])
    assert compare_fields(bill, truth)[2].count("line.extra") == 5
