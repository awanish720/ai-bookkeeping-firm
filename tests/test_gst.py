"""Tests for agent/gst.py.

The key test replays all 60 truth bills through validator + ledger as if extraction were
perfect, then demands the engine's draft equal the expected draft in the truth manifest."""
import json
from decimal import Decimal

import pytest

from agent import gst
from data.generate_bills import CATALOGUE
from tests.test_validate import CLIENT, MONTH, ROOT, TRUTH, truth_to_bill
from tools import gst_rates
from tools.extract import ExtractedBill
from tools.ledger import Ledger
from tools.validate import validate_bill

MANIFEST = json.loads((ROOT / "data" / "truth" / "_manifest.json").read_text())


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path / "gst.db")
    yield led
    led.close()


def replay_truth_into(ledger):
    """The agent's decision loop with perfect extraction: post if clean, else queue."""
    for path in TRUTH:
        t = json.loads(path.read_text())
        bill = truth_to_bill(t)
        result = validate_bill(bill, CLIENT, MONTH, ledger.is_duplicate)
        image = t["image"]
        if result.issues:
            ledger.queue_for_review(bill, result.kind, MONTH, image, result.issues)
        else:
            ledger.post_bill(bill, result.kind, MONTH, image)


def test_rate_table_matches_the_verified_catalogue():
    for item in CATALOGUE:
        assert gst_rates.lookup_slab(item.name) == item.slab
        assert gst_rates.lookup_slab("  " + item.name.upper() + " ") == item.slab   # case/space tolerant
    assert gst_rates.lookup_slab("Unknown Gadget") is None


def test_engine_reproduces_the_expected_draft_exactly(ledger):
    replay_truth_into(ledger)
    draft = gst.compute_draft(ledger, MONTH, CLIENT)
    expected = MANIFEST["expected_draft"]
    for key in ("output_tax", "itc_eligible", "itc_on_hold", "net_payable"):
        assert draft[key] == expected[key], key
    assert draft["bill_counts"]["duplicates_excluded"] == 2
    assert draft["bill_counts"]["credit_on_hold"] == 3       # the three invalid-GSTIN purchases
    assert draft["bill_counts"]["pending_not_in_figures"] == 0
    assert draft["label"] == "Draft for accountant approval" and draft["not_filed"] is True


def test_held_credit_is_not_netted_but_shown(ledger):
    replay_truth_into(ledger)
    d = gst.compute_draft(ledger, MONTH, CLIENT)
    for h in gst.HEADS:
        assert Decimal(d["net_if_held_credit_approved"][h]) == Decimal(d["net_payable"][h]) - Decimal(d["itc_on_hold"][h])
    assert any(Decimal(v) > 0 for v in d["itc_on_hold"].values())


def review_item(codes, kind="purchase", bill=None):
    bill = bill or truth_to_bill(json.loads(TRUTH[0].read_text()))
    return {"id": 1, "image": "X.png", "kind": kind, "codes": codes, "reasons": [],
            "payload": bill.model_dump_json()}


def test_unreadable_or_unknown_bills_are_left_out_not_guessed():
    for codes, kind in [(["low_confidence"], "purchase"), (["not_client_bill"], None),
                        (["gstin_buyer_invalid"], "purchase"), (["date_out_of_month"], "sale")]:
        entry = gst.classify_review(review_item(codes, kind), CLIENT)
        assert entry.treatment == "unresolved", codes
        assert all(v == 0 for v in entry.tax.values())


def test_old_rate_with_unknown_item_is_unresolved_not_guessed():
    bill = truth_to_bill(json.loads(TRUTH[0].read_text()))
    bill.lines[0].item_name, bill.lines[0].gst_rate = "Mystery Item", 12
    entry = gst.classify_review(review_item(["old_rate"], "sale", bill), CLIENT)
    assert entry.treatment == "unresolved" and "rate table" in entry.note


def test_old_rate_sale_counts_in_output_at_the_correct_slab():
    bill = truth_to_bill(json.loads(TRUTH[0].read_text()))
    item = bill.lines[0].item_name
    correct = gst_rates.lookup_slab(item)
    bill.lines[0].gst_rate = 12 if correct == 5 else 28
    entry = gst.classify_review(review_item(["old_rate"], "sale", bill), CLIENT)
    assert entry.treatment == "output"
    clean = gst.classify_review(review_item(["total_mismatch"], "sale", truth_to_bill(json.loads(TRUTH[0].read_text()))), CLIENT)
    # Fixing the slab gives the same tax as the untouched bill would.
    if correct in (5, 40):
        assert entry.tax == clean.tax
