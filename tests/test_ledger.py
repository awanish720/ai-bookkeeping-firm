"""Tests for tools/ledger.py using a throwaway database file."""
import json
import sqlite3
from decimal import Decimal

import pytest

from tests.test_validate import TRUTH, truth_to_bill
from tools.ledger import Ledger
from tools.validate import Issue

MONTH = "2026-11"


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path / "test.db")
    yield led
    led.close()


def sample_bill(n=0):
    return truth_to_bill(json.loads(TRUTH[n].read_text()))


def test_post_then_duplicate_is_detected(ledger):
    bill = sample_bill()
    assert not ledger.is_duplicate(bill.seller_gstin, bill.invoice_no)
    ledger.post_bill(bill, "purchase", MONTH, "B001.png")
    assert ledger.is_duplicate(bill.seller_gstin, bill.invoice_no)
    assert ledger.counts(MONTH) == {"posted": 1, "flagged": 0, "failed": 0}


def test_database_itself_refuses_a_double_post(ledger):
    bill = sample_bill()
    ledger.post_bill(bill, "purchase", MONTH, "B001.png")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.post_bill(bill, "purchase", MONTH, "B042.png")


def test_review_queue_and_failures_are_counted_and_block_duplicates(ledger):
    bill = sample_bill()
    ledger.queue_for_review(bill, "purchase", MONTH, "B002.png", [Issue("total_mismatch", "total is off")])
    ledger.record_failure(MONTH, "B003.png", "not a readable image")
    assert ledger.counts(MONTH) == {"posted": 0, "flagged": 1, "failed": 1}
    assert ledger.is_duplicate(bill.seller_gstin, bill.invoice_no)      # a queued bill still counts as seen


def test_money_is_stored_exactly(ledger):
    bill = sample_bill()
    ledger.post_bill(bill, "purchase", MONTH, "B001.png")
    stored = ledger.db.execute("SELECT total FROM posted_bills").fetchone()[0]
    assert stored == f"{bill.total:.2f}"
    assert ledger.posted_total(MONTH, "purchase") == Decimal(stored)


def test_reset_month_makes_a_rerun_clean(ledger):
    ledger.post_bill(sample_bill(), "purchase", MONTH, "B001.png")
    ledger.record_failure(MONTH, "B009.png", "x")
    ledger.reset_month(MONTH)
    assert ledger.counts(MONTH) == {"posted": 0, "flagged": 0, "failed": 0}


def test_approve_posts_the_bill_and_marks_the_queue_entry(ledger):
    bill = sample_bill()
    rid = ledger.queue_for_review(bill, "purchase", MONTH, "B002.png", [Issue("total_mismatch", "off")])
    assert ledger.counts(MONTH)["posted"] == 0
    ledger.approve_review(rid)
    assert ledger.counts(MONTH)["posted"] == 1
    assert ledger.review_items(MONTH) == []                       # no longer pending
    assert ledger.decided_reviews(MONTH)[0]["status"] == "approved"
    with pytest.raises(ValueError, match="not waiting"):
        ledger.approve_review(rid)                                # cannot approve twice


def test_approving_a_duplicate_is_refused_not_double_counted(ledger):
    bill = sample_bill()
    ledger.post_bill(bill, "purchase", MONTH, "B001.png")
    rid = ledger.queue_for_review(bill, "purchase", MONTH, "B042.png", [Issue("duplicate", "seen")])
    with pytest.raises(ValueError, match="double count"):
        ledger.approve_review(rid)
    assert ledger.counts(MONTH)["posted"] == 1


def test_bill_of_unknown_direction_cannot_be_approved_but_can_be_rejected(ledger):
    rid = ledger.queue_for_review(sample_bill(), None, MONTH, "B003.png", [Issue("not_client_bill", "x")])
    with pytest.raises(ValueError, match="purchase or a sale"):
        ledger.approve_review(rid)
    ledger.reject_review(rid)
    assert ledger.decided_reviews(MONTH)[0]["status"] == "rejected"
    assert ledger.review_items(MONTH) == []
