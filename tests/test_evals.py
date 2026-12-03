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


# ---- GST exact match, measured on auto-processed bills only

import pytest
from evals.run_evals import gst_exact_auto_only
from tests.test_gst import replay_truth_into
from tests.test_validate import CLIENT, MONTH
from tools.ledger import Ledger


@pytest.fixture
def replayed(tmp_path):
    db = tmp_path / "e.db"
    led = Ledger(db)
    replay_truth_into(led)
    posted = {img[:-4] for (img,) in led.db.execute("SELECT source_image FROM posted_bills")}
    led.close()
    truths = {p.stem: json.loads(p.read_text()) for p in TRUTH}
    return db, truths, posted


def test_perfect_reading_matches_exactly_on_the_posted_bills(replayed):
    db, truths, posted = replayed
    ok, mismatch = gst_exact_auto_only(db, MONTH, truths, CLIENT, posted)
    assert ok and mismatch == {} and 0 < len(posted) < 60      # flagged bills are rightly outside this measure


def test_a_silently_wrong_posted_bill_breaks_the_auto_only_match(replayed):
    db, truths, posted = replayed
    led = Ledger(db)
    led.db.execute("UPDATE posted_lines SET amount = '99999.00' WHERE rowid = "
                   "(SELECT rowid FROM posted_lines LIMIT 1)")
    led.db.commit()
    led.close()
    ok, mismatch = gst_exact_auto_only(db, MONTH, truths, CLIENT, posted)
    assert not ok and mismatch
