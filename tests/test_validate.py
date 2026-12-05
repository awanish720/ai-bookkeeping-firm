"""Tests for tools/validate.py. No LLM and no network.

The big one runs the validators over all 60 truth files (as if the model had read every
bill perfectly) and checks each planted error is caught and nothing else is flagged."""
import json
import random
from pathlib import Path

import pytest

from data.generate_bills import make_gstin, corrupt_gstin
from tools.extract import ExtractedBill, ExtractedLine
from tools.validate import (gstin_checksum_char, is_valid_gstin, validate_bill)

ROOT = Path(__file__).resolve().parent.parent
TRUTH = sorted((ROOT / "data" / "truth").glob("B*.json"))
CLIENT = json.loads((ROOT / "data" / "client.json").read_text())
MONTH = "2026-11"


def truth_to_bill(t: dict) -> ExtractedBill:
    """Printed values in a truth file -> what a perfect extraction would return."""
    tot = t["totals"]
    return ExtractedBill(
        is_bill=True, invoice_no=t["invoice_no"], date=t["date"],
        seller_name=t["seller"]["name"], seller_gstin=t["seller"]["gstin"],
        buyer_name=t["buyer"]["name"], buyer_gstin=t["buyer"]["gstin"],
        lines=[ExtractedLine(item_name=l["item_name"], qty=float(l["qty"]), unit=l["unit"],
                             rate=float(l["rate"]), gst_rate=l["gst_rate"], amount=float(l["taxable"]))
               for l in t["lines"]],
        taxable_total=float(tot["taxable"]), cgst_total=float(tot["cgst"]), sgst_total=float(tot["sgst"]),
        igst_total=float(tot["igst"]), round_off=float(tot["round_off"]), total=float(tot["total"]),
        confidence=0.95, unclear_fields=[])


def codes(result) -> set:
    return {i.code for i in result.issues}


# ----------------------------------------------------------------- GSTIN ----

def test_generated_gstins_pass_and_corrupted_ones_fail():
    rng = random.Random(1)
    for _ in range(300):
        g = make_gstin(rng, "33")
        assert is_valid_gstin(g)
        assert not is_valid_gstin(corrupt_gstin(g, rng))


def test_gstin_format_rules():
    assert not is_valid_gstin("")
    assert not is_valid_gstin("33KQQPH9986Z9Z")          # 14 chars
    assert not is_valid_gstin("33kqqph9986z9z!")         # illegal character
    g = make_gstin(random.Random(2), "29")
    assert is_valid_gstin(g.lower())                     # case does not matter
    assert gstin_checksum_char(g[:14]) == g[14]


# ---------------------------------------------- the 60 truth files, end to end ----

def test_every_planted_error_is_caught_and_nothing_else_is_flagged():
    expected_codes = {"wrong_total": {"total_mismatch"}, "invalid_gstin": {"gstin_seller_invalid"},
                      "old_rate": {"old_rate"}, "duplicate": {"duplicate"}}
    seen = set()
    def is_duplicate(gstin, invoice_no):
        return (gstin, invoice_no) in seen
    assert len(TRUTH) == 60
    for path in TRUTH:                                   # bill order, like a real run
        t = json.loads(path.read_text())
        bill = truth_to_bill(t)
        result = validate_bill(bill, CLIENT, MONTH, is_duplicate)
        seen.add((bill.seller_gstin.upper(), bill.invoice_no))
        planted = (t["planted_error"] or {}).get("type")
        want = expected_codes.get(planted, set())        # clean and image-defect bills: no issues
        assert codes(result) == want, f"{t['bill_id']} ({planted}): got {codes(result)}"
        assert result.kind == t["kind"], t["bill_id"]
        assert result.interstate == t["interstate"], t["bill_id"]


# ----------------------------------------------------- single-check examples ----

def clean_bill() -> ExtractedBill:
    for path in TRUTH:
        t = json.loads(path.read_text())
        if t["planted_error"] is None and t["kind"] == "purchase":
            return truth_to_bill(t)


def test_clean_bill_passes():
    assert validate_bill(clean_bill(), CLIENT, MONTH).ok


def test_old_slab_flagged_but_only_after_the_change_date():
    bill = clean_bill()
    bill.lines[0].gst_rate = 12
    assert "old_rate" in codes(validate_bill(bill, CLIENT, MONTH))
    bill.date = "2025-08-15"                              # before 22 Sep 2025, 12% was legal
    assert "old_rate" not in codes(validate_bill(bill, CLIENT, "2025-08"))


def test_nonsense_slab_flagged():
    bill = clean_bill()
    bill.lines[0].gst_rate = 7
    assert "invalid_slab" in codes(validate_bill(bill, CLIENT, MONTH))


def test_wrong_tax_head_for_supply_type():
    bill = clean_bill()
    bill.igst_total, bill.cgst_total, bill.sgst_total = bill.cgst_total + bill.sgst_total, 0, 0
    assert "tax_head_mismatch" in codes(validate_bill(bill, CLIENT, MONTH))


def test_bill_dated_outside_the_month():
    bill = clean_bill()
    bill.date = "2026-10-30"
    assert codes(validate_bill(bill, CLIENT, MONTH)) == {"date_out_of_month"}


def test_bill_for_someone_else():
    bill = clean_bill()
    bill.buyer_gstin = make_gstin(random.Random(5), "33")
    assert "not_client_bill" in codes(validate_bill(bill, CLIENT, MONTH))


def test_missing_invoice_number():
    bill = clean_bill()
    bill.invoice_no = " "
    assert "invoice_no_missing" in codes(validate_bill(bill, CLIENT, MONTH))


# ------------------------------------------------------------ normalize.py ----

from tools.normalize import edit_distance, normalize_bill, repair_gstin, snap_to_client


def test_letter_digit_confusion_is_repaired_only_if_checksum_then_passes():
    good = "33AWLFO6169R8ZX"                      # fictional GSTIN with a letter O inside
    assert is_valid_gstin(good)
    fixed, note = repair_gstin(good.replace("O", "0"))
    assert fixed == good and note
    # A GSTIN whose checksum is genuinely wrong must NOT be "repaired" into validity.
    bad = good[:14] + ("A" if good[14] != "A" else "B")
    assert repair_gstin(bad) == (bad, "")


def test_planted_corrupt_supplier_gstin_is_never_snapped_or_repaired():
    t = next(json.loads(p.read_text()) for p in TRUTH
             if (json.loads(p.read_text())["planted_error"] or {}).get("type") == "invalid_gstin")
    bill = truth_to_bill(t)
    printed = bill.seller_gstin
    assert normalize_bill(bill, CLIENT["gstin"]) == [] and bill.seller_gstin == printed
    assert "gstin_seller_invalid" in codes(validate_bill(bill, CLIENT, MONTH))


def test_clients_own_gstin_with_a_dropped_digit_is_snapped():
    mine = CLIENT["gstin"]
    dropped = mine[:9] + mine[10:]               # one character missing
    assert snap_to_client(dropped, mine)[0] == mine
    other = make_gstin(random.Random(9), "33")
    assert snap_to_client(other, mine) == (other, "")      # a different shop is left alone
    assert edit_distance("kitten", "sitting") == 3



# ---- right slab for the item (rate table verified against the official chart through Olostep)

def test_a_current_but_wrong_slab_for_a_known_item_is_flagged():
    bill = clean_bill()
    line = bill.lines[0]
    line.gst_rate = 18 if line.gst_rate != 18 else 5          # still a real slab, but the wrong one for this item
    found = [i for i in validate_bill(bill, CLIENT, MONTH).issues if i.code == "rate_mismatch"]
    assert found and line.item_name in found[0].message


def test_an_unknown_item_is_not_judged():
    bill = clean_bill()
    bill.lines[0].item_name, bill.lines[0].gst_rate = "Some Item We Do Not Stock", 18
    assert "rate_mismatch" not in codes(validate_bill(bill, CLIENT, MONTH))


def test_an_abolished_slab_is_reported_once_as_old_rate_not_also_as_a_mismatch():
    bill = clean_bill()
    bill.lines[0].gst_rate = 12
    assert codes(validate_bill(bill, CLIENT, MONTH)) >= {"old_rate"}
    assert "rate_mismatch" not in codes(validate_bill(bill, CLIENT, MONTH))
