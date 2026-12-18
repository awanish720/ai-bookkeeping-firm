"""Edit-then-approve: the reviewer corrects fields, GST is recalculated, both versions are kept, and it is audited."""
import json
from decimal import ROUND_HALF_UP, Decimal

import pytest

from agent import gst
from tests.test_api import MONTH, client, db, pending, reads_as  # noqa: F401  (fixtures)
from tests.test_validate import CLIENT, TRUTH, truth_to_bill
from tools import correct
from tools.ledger import Ledger
from tools.extract import ExtractedBill
from tools.validate import Issue

B003_GOOD_GSTIN = "33NQZHM8469P9ZC"          # truth file: B003 prints ...9ZT (fails the checksum)


def stored(db, review_id):
    led = Ledger(db)
    try:
        return led, led.db.execute("SELECT payload, status FROM review_queue WHERE id = ?", (review_id,)).fetchone()
    finally:
        led.close()


def posted_row(db, image):
    led = Ledger(db)
    try:
        return led.db.execute("SELECT id, seller_gstin, taxable, cgst, sgst, igst, round_off, total, kind "
                              "FROM posted_bills WHERE source_image = ?", (image,)).fetchone()
    finally:
        led.close()


def test_correcting_a_quantity_recalculates_gst_and_totals_exactly(client, db):
    item = pending(db, "total_mismatch")
    original = ExtractedBill.model_validate_json(item["payload"])
    r = client.post(f"/review/{item['id']}/approve", json={"lines": [{"index": 0, "qty": original.lines[0].qty + 1}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "approved" and body["remaining_issues"] == []
    # What the posted bill must be, worked out independently with Decimal.
    lines = [(Decimal(str(l.rate)) * Decimal(str(l.qty + (1 if i == 0 else 0))), l.gst_rate) for i, l in enumerate(original.lines)]
    amounts = [a.quantize(Decimal("0.01"), ROUND_HALF_UP) for a, _ in lines]
    taxable = sum(amounts)
    half = sum((a * s / 200).quantize(Decimal("0.01"), ROUND_HALF_UP) for a, (_, s) in zip(amounts, lines))
    exact = taxable + 2 * half
    row = posted_row(db, item["image"])
    assert (Decimal(row[2]), Decimal(row[3]), Decimal(row[4]), Decimal(row[5])) == (taxable, half, half, Decimal("0"))
    assert Decimal(row[7]) == exact.quantize(Decimal("1"), ROUND_HALF_UP) and Decimal(row[6]) == Decimal(row[7]) - exact
    fields = {c["field"]: c for c in body["changes"]}
    assert fields["lines[0].qty"]["derived"] is False and fields["lines[0].amount"]["derived"] is True
    assert fields["total"]["derived"] is True and fields["total"]["original"] != fields["total"]["corrected"]


def test_original_and_corrected_values_are_both_kept(client, db):
    item = pending(db, "total_mismatch")
    original = json.loads(item["payload"])
    client.post(f"/review/{item['id']}/approve", json={"invoice_no": "FIXED/001"})
    edit = client.get(f"/months/{MONTH}/edits").json()
    assert len(edit) == 1
    assert edit[0]["original"]["invoice_no"] == original["invoice_no"] and edit[0]["corrected"]["invoice_no"] == "FIXED/001"
    assert edit[0]["posted_bill_id"] and edit[0]["actor"] == "api"
    _, row = stored(db, item["id"])
    assert json.loads(row[0])["invoice_no"] == original["invoice_no"] and row[1] == "approved"     # queue keeps the original


def test_the_edit_is_in_the_audit_log_with_the_changes(client, db):
    item = pending(db, "total_mismatch")
    client.post(f"/review/{item['id']}/approve", json={"invoice_no": "FIXED/002"})
    log = client.get(f"/months/{MONTH}/audit", params={"image": item["image"]}).json()
    assert [e["action"] for e in log] == ["queued", "posted", "approved_with_edits"]
    last = log[-1]
    assert last["from_status"] == "review:pending" and last["to_status"] == "review:approved"
    assert any(c["field"] == "invoice_no" and c["corrected"] == "FIXED/002" for c in last["detail"]["changes"])


def test_fixing_an_invalid_gstin_releases_the_held_credit_in_the_draft(client, db):
    led = Ledger(db)
    item = next(i for i in led.review_items(MONTH) if i["image"] == "B003.png")
    led.close()
    assert item["codes"] == ["gstin_seller_invalid"]
    before = client.get(f"/months/{MONTH}/draft").json()
    r = client.post(f"/review/{item['id']}/approve", json={"seller_gstin": B003_GOOD_GSTIN.lower()})   # case is normalised
    assert r.status_code == 200 and r.json()["remaining_issues"] == []
    assert posted_row(db, "B003.png")[1] == B003_GOOD_GSTIN
    after = client.get(f"/months/{MONTH}/draft").json()
    assert after["bill_counts"]["credit_on_hold"] == before["bill_counts"]["credit_on_hold"] - 1
    assert after["itc_eligible"] != before["itc_eligible"]          # the credit now counts


def test_a_bill_of_unknown_direction_becomes_approvable_once_the_gstin_is_fixed(client, db):
    t = json.loads(TRUTH[0].read_text())
    bill = truth_to_bill(t)
    right = bill.buyer_gstin if t["kind"] == "purchase" else bill.seller_gstin
    bill.seller_gstin, bill.buyer_gstin = ("29ABCDE1234F1Z5", bill.buyer_gstin) if t["kind"] == "sale" else (bill.seller_gstin, "29ABCDE1234F1Z5")
    led = Ledger(db)
    rid = led.queue_for_review(bill, None, MONTH, "X1.png", [Issue("not_client_bill", "x")])
    led.close()
    assert client.post(f"/review/{rid}/approve").status_code == 422                    # as printed: refused
    r = client.post(f"/review/{rid}/approve", json={"invoice_no": "NEW/1", **({"seller_gstin": right} if t["kind"] == "sale" else {"buyer_gstin": right})})
    assert r.status_code == 200, r.text
    assert posted_row(db, "X1.png")[8] == t["kind"]                                    # direction worked out from the GSTIN


@pytest.mark.parametrize("body,fragment", [
    ({"total": 99999}, "422"),                                  # totals are recalculated, never typed
    ({"invoice_no": "FIX"}, "ok"),
    ({"lines": [{"index": 99, "qty": 1}]}, "no line number"),
    ({"lines": [{"index": 0, "qty": "many"}]}, "float_parsing"),
    ({"date": "5 Nov"}, "YYYY-MM-DD"),
])
def test_bad_corrections_are_refused_and_nothing_is_posted(client, db, body, fragment):
    item = pending(db, "total_mismatch")
    r = client.post(f"/review/{item['id']}/approve", json=body)
    if fragment == "ok":
        assert r.status_code == 200
        return
    assert r.status_code == 422 and (fragment == "422" or fragment in str(r.json()["detail"])), r.text
    assert posted_row(db, item["image"]) is None
    assert any(i["id"] == item["id"] for i in client.get(f"/months/{MONTH}/review").json())    # still waiting


def test_a_correction_that_changes_nothing_is_refused(client, db):
    item = pending(db, "total_mismatch")
    same = json.loads(item["payload"])["invoice_no"]
    r = client.post(f"/review/{item['id']}/approve", json={"invoice_no": same})
    assert r.status_code == 422 and "Nothing was changed" in r.json()["detail"]


def test_a_correction_that_leaves_the_direction_unclear_is_refused(client, db):
    item = pending(db, "total_mismatch")
    r = client.post(f"/review/{item['id']}/approve", json={"seller_gstin": "29ABCDE1234F1Z5", "buyer_gstin": "29ABCDE1234F1Z5"})
    assert r.status_code == 422 and "purchase or a sale" in r.json()["detail"]


def test_a_correction_that_is_still_wrong_is_approved_with_warnings(client, db):
    item = pending(db, "total_mismatch")
    r = client.post(f"/review/{item['id']}/approve", json={"lines": [{"index": 0, "gst_rate": 12}]})
    assert r.status_code == 200 and "old_rate" in [i["code"] for i in r.json()["remaining_issues"]]


def test_editing_needs_the_api_key_and_masks_gstins_in_the_edit_record(client, db, monkeypatch):
    monkeypatch.setenv("API_KEY", "k")
    led = Ledger(db)
    item = next(i for i in led.review_items(MONTH) if i["image"] == "B003.png")
    led.close()
    url = f"/review/{item['id']}/approve"
    assert client.post(url, json={"seller_gstin": B003_GOOD_GSTIN}).status_code == 401
    assert client.post(url, json={"seller_gstin": B003_GOOD_GSTIN}, headers={"X-API-Key": "k"}).status_code == 200
    text = client.get(f"/months/{MONTH}/edits", headers={"X-API-Key": "k"}).text
    assert B003_GOOD_GSTIN not in text and "33NQZHM8469P9ZT" not in text and "*" in text
    assert B003_GOOD_GSTIN not in client.get(f"/months/{MONTH}/audit", headers={"X-API-Key": "k"}).text


def test_plain_approve_is_unchanged_and_records_no_edit(client, db):
    item = pending(db, "total_mismatch")
    assert client.post(f"/review/{item['id']}/approve").status_code == 200
    assert client.get(f"/months/{MONTH}/edits").json() == []
    led = Ledger(db)
    assert led.audit_entries(MONTH, item["image"])[-1]["action"] == "approved"
    led.close()


def test_apply_corrections_directly_leaves_the_input_untouched():
    bill = truth_to_bill(json.loads(TRUTH[0].read_text()))
    snapshot = bill.model_dump()
    out = correct.apply_corrections(bill, {"seller_name": "Renamed Stores"}, CLIENT, MONTH)
    assert bill.model_dump() == snapshot and out["bill"].seller_name == "Renamed Stores"
