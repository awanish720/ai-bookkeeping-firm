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
    for key in ("output_tax", "itc_eligible", "itc_on_hold", "net_payable", "credit_carried_forward",
                "net_if_held_credit_approved"):
        assert draft[key] == expected[key], key
    assert draft["bill_counts"]["duplicates_excluded"] == 2
    # three invalid-GSTIN purchases + the one old-rate purchase
    assert draft["bill_counts"]["credit_on_hold"] == 4
    assert draft["bill_counts"]["pending_not_in_figures"] == 0
    assert draft["label"] == "Draft for accountant approval" and draft["not_filed"] is True


def test_held_credit_is_shown_and_approving_it_can_only_lower_the_payable_tax(ledger):
    replay_truth_into(ledger)
    d = gst.compute_draft(ledger, MONTH, CLIENT)
    total = lambda key: sum(Decimal(v) for v in d[key].values())
    assert total("itc_on_hold") > 0
    assert total("net_if_held_credit_approved") < total("net_payable")
    assert total("net_payable") - total("net_if_held_credit_approved") <= total("itc_on_hold")


def test_credit_is_used_in_the_legal_order():
    zero = Decimal("0")
    D_ = Decimal
    out = {"cgst": D_("100"), "sgst": D_("100"), "igst": zero}
    cr = {"cgst": D_("10"), "sgst": D_("10"), "igst": D_("50")}
    payable, carry, used = gst.utilise(out, cr)
    # IGST credit goes to CGST first (50 of 100), CGST/SGST credit to their own head.
    assert payable == {"cgst": D_("40"), "sgst": D_("90"), "igst": zero}
    assert carry == {"cgst": zero, "sgst": zero, "igst": zero}
    assert used["igst"]["cgst"] == D_("50")
    # CGST credit can never be set against SGST tax.
    payable, carry, _ = gst.utilise({"cgst": zero, "sgst": D_("100"), "igst": zero},
                                    {"cgst": D_("30"), "sgst": zero, "igst": zero})
    assert payable["sgst"] == D_("100") and carry["cgst"] == D_("30")


def test_net_payable_is_cash_not_credit_in_the_realistic_data(ledger):
    replay_truth_into(ledger)
    d = gst.compute_draft(ledger, MONTH, CLIENT)
    assert all(Decimal(v) >= 0 for v in d["net_payable"].values())
    assert sum(Decimal(v) for v in d["net_payable"].values()) > 0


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



def test_a_wrong_slab_purchase_has_its_credit_held_at_the_correct_slab():
    bill = truth_to_bill(json.loads(TRUTH[0].read_text()))
    correct = gst_rates.lookup_slab(bill.lines[0].item_name)
    bill.lines[0].gst_rate = 18 if correct != 18 else 5
    held = gst.classify_review(review_item(["rate_mismatch"], "purchase", bill), CLIENT)
    clean = gst.classify_review(review_item(["total_mismatch"], "purchase", truth_to_bill(json.loads(TRUTH[0].read_text()))), CLIENT)
    assert held.treatment == "input_on_hold" and held.tax == clean.tax      # amounts use the verified slab


def test_a_wrong_slab_sale_counts_in_output_at_the_correct_slab():
    bill = truth_to_bill(json.loads(TRUTH[0].read_text()))
    correct = gst_rates.lookup_slab(bill.lines[0].item_name)
    bill.lines[0].gst_rate = 18 if correct != 18 else 5
    entry = gst.classify_review(review_item(["rate_mismatch"], "sale", bill), CLIENT)
    clean = gst.classify_review(review_item(["total_mismatch"], "sale", truth_to_bill(json.loads(TRUTH[0].read_text()))), CLIENT)
    assert entry.treatment == "output" and entry.tax == clean.tax


def test_an_item_missing_from_the_rate_table_stays_pending_never_guessed(ledger):
    """An old 12% rate on an item the table does not know cannot be corrected, so the bill is pending (not in the
    figures) rather than counted at a guessed slab. Holds however large the table grows."""
    t = next(json.loads(p.read_text()) for p in TRUTH if (json.loads(p.read_text())["planted_error"] or {}).get("type") == "old_rate"
             and json.loads(p.read_text())["kind"] == "sale")
    bill = truth_to_bill(t)
    bill.lines[t["planted_error"]["line_index"]].item_name = "Mystery Gadget 9000"
    assert gst_rates.lookup_slab("Mystery Gadget 9000") is None
    result = validate_bill(bill, CLIENT, MONTH, ledger.is_duplicate)
    ledger.queue_for_review(bill, result.kind, MONTH, "Z1.png", result.issues)
    entry = gst.classify_review(ledger.review_items(MONTH)[0], CLIENT)
    assert entry.treatment == "unresolved" and "Mystery Gadget 9000" in entry.note
    draft = gst.compute_draft(ledger, MONTH, CLIENT)
    assert draft["bill_counts"]["pending_not_in_figures"] == 1 and draft["pending_bills"][0]["image"] == "Z1.png"
