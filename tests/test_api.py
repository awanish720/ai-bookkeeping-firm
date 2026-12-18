"""Tests for app/api.py with FastAPI's test client: no network, no API key, no real model."""
import json

import pytest
from fastapi.testclient import TestClient

from agent import llm
from app import api
from tests.test_gst import MANIFEST, replay_truth_into
from tests.test_validate import MONTH, TRUTH, truth_to_bill
from tools.extract import ExtractError, ExtractionResult, NotABillError
from tools.ledger import Ledger
from tools.validate import Issue


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "api.db"
    monkeypatch.setenv("LEDGER_DB", str(path))
    monkeypatch.delenv("API_KEY", raising=False)
    led = Ledger(path)
    replay_truth_into(led)
    led.close()
    return path


@pytest.fixture
def client(db):
    return TestClient(api.app)


@pytest.fixture
def empty_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "empty.db"))
    monkeypatch.delenv("API_KEY", raising=False)
    return TestClient(api.app)


def pending(db, code):
    led = Ledger(db)
    try:
        return next(i for i in led.review_items(MONTH) if code in i["codes"])
    finally:
        led.close()


def posted_count(db):
    led = Ledger(db)
    try:
        return led.counts(MONTH)["posted"]
    finally:
        led.close()


# --------------------------------------------------------------- read routes ----

def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["files_nothing"] is True


def test_summary_counts(client):
    body = client.get(f"/months/{MONTH}/summary").json()
    assert body["posted"] > 0 and body["pending_review"] > 0 and body["failed"] == 0


def test_draft_matches_the_truth_and_is_labelled(client):
    draft = client.get(f"/months/{MONTH}/draft").json()
    assert draft["label"] == "Draft for accountant approval" and draft["not_filed"] is True
    for key in ("output_tax", "itc_eligible", "itc_on_hold", "net_payable"):
        assert draft[key] == MANIFEST["expected_draft"][key], key


def test_review_queue_lists_reasons_and_draft_treatment(client):
    items = client.get(f"/months/{MONTH}/review").json()
    assert items and all(i["reasons"] and i["treatment_in_draft"] for i in items)
    dup = next(i for i in items if "duplicate" in i["codes"])
    assert dup["treatment_in_draft"] == "excluded"


def test_posted_bills_list(client):
    bills = client.get(f"/months/{MONTH}/bills").json()
    assert bills and {"invoice_no", "seller_gstin", "total"} <= set(bills[0])


@pytest.mark.parametrize("bad", ["2026-13", "2026-1", "november", "2026-11-01"])
def test_a_bad_month_is_rejected(client, bad):
    assert client.get(f"/months/{bad}/draft").status_code == 422


def test_an_empty_month_returns_an_empty_draft_not_an_error(empty_client):
    assert empty_client.get(f"/months/{MONTH}/review").json() == []
    assert empty_client.get(f"/months/{MONTH}/draft").status_code == 200


# ------------------------------------------------------------ decision routes ----

def test_approve_posts_the_bill_and_a_second_approve_is_404(client, db):
    item = pending(db, "total_mismatch")
    before = posted_count(db)
    r = client.post(f"/review/{item['id']}/approve")
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["posted_bill_id"]
    assert posted_count(db) == before + 1
    assert client.post(f"/review/{item['id']}/approve").status_code == 404


def test_approving_a_duplicate_is_a_409_and_nothing_is_posted(client, db):
    item = pending(db, "duplicate")
    before = posted_count(db)
    r = client.post(f"/review/{item['id']}/approve")
    assert r.status_code == 409 and "double count" in r.json()["detail"]
    assert posted_count(db) == before


def test_a_bill_of_unknown_direction_cannot_be_approved(client, db):
    led = Ledger(db)
    rid = led.queue_for_review(truth_to_bill(json.loads(TRUTH[0].read_text())), None, MONTH, "X.png",
                               [Issue("not_client_bill", "x")])
    led.close()
    assert client.post(f"/review/{rid}/approve").status_code == 422
    assert client.post(f"/review/{rid}/reject").status_code == 200


def test_reject_removes_it_from_the_queue_and_unknown_ids_are_404(client, db):
    item = pending(db, "old_rate")
    assert client.post(f"/review/{item['id']}/reject").json()["status"] == "rejected"
    ids = [i["id"] for i in client.get(f"/months/{MONTH}/review").json()]
    assert item["id"] not in ids
    assert client.post("/review/999999/reject").status_code == 404
    assert client.post("/review/999999/approve").status_code == 404


def test_approving_changes_the_draft(client, db):
    item = pending(db, "gstin_seller_invalid")
    before = client.get(f"/months/{MONTH}/draft").json()
    client.post(f"/review/{item['id']}/approve")
    after = client.get(f"/months/{MONTH}/draft").json()
    assert after["itc_eligible"] != before["itc_eligible"] and after["bill_counts"]["credit_on_hold"] == \
        before["bill_counts"]["credit_on_hold"] - 1


# -------------------------------------------------------------------- API key ----

GET_ROUTES = ["/health", f"/months/{MONTH}/summary", f"/months/{MONTH}/draft",
              f"/months/{MONTH}/bills", f"/months/{MONTH}/review"]


@pytest.mark.parametrize("route", GET_ROUTES)
def test_with_a_key_set_every_get_route_needs_it(client, monkeypatch, route):
    monkeypatch.setenv("API_KEY", "s3cret")
    assert client.get(route).status_code == 401
    assert client.get(route, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get(route, headers={"X-API-Key": "s3cret"}).status_code == 200


def test_with_a_key_set_posts_need_it_too(client, db, monkeypatch):
    monkeypatch.setenv("API_KEY", "s3cret")
    item = pending(db, "total_mismatch")
    assert client.post(f"/review/{item['id']}/approve").status_code == 401
    assert client.post(f"/review/{item['id']}/approve", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post(f"/bills/check?month={MONTH}", content=PNG).status_code == 401
    assert client.post(f"/review/{item['id']}/approve", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_without_a_key_set_the_api_stays_open(client):
    assert all(client.get(r).status_code == 200 for r in GET_ROUTES)


# ----------------------------------------------------------------- GSTIN masking ----

import re

FULL_GSTIN = re.compile(r"\b\d{2}[0-9A-Z]{13}\b")


def test_mask_gstin_shows_first_two_and_last_three():
    assert api.mask_gstin("27AABCU9603R1ZX") == "27**********1ZX"
    assert api.mask_gstin("27AABCU9603R1ZX").__len__() == 15
    assert api.mask_gstin("") == "" and api.mask_gstin("AB1") == "AB1"      # too short to hide anything


def test_no_response_contains_a_full_gstin(client):
    """Every read route, with real GSTINs in the ledger: none may appear unmasked, even inside messages."""
    seen_masked = False
    for route in GET_ROUTES:
        text = client.get(route).text
        assert not FULL_GSTIN.search(text), route
        seen_masked = seen_masked or "**********" in text
    assert seen_masked, "expected at least one masked GSTIN somewhere"
    bills = client.get(f"/months/{MONTH}/bills").json()
    assert all(b["seller_gstin"][:2].isdigit() and "*" in b["seller_gstin"] for b in bills)
    assert client.get(f"/months/{MONTH}/draft").json()["client_gstin"].count("*") == 10


def test_gstins_inside_issue_messages_are_masked_too(client, db):
    """'Seller GSTIN <value> fails the checksum' is a review reason: the value must be masked."""
    items = client.get(f"/months/{MONTH}/review").json()
    bad = next(i for i in items if "gstin_seller_invalid" in i["codes"])
    assert any("fails the checksum" in r for r in bad["reasons"])
    assert not FULL_GSTIN.search(" ".join(bad["reasons"]))
    assert "*" in " ".join(bad["reasons"])


def test_masking_does_not_change_what_is_stored(client, db):
    client.get(f"/months/{MONTH}/bills")
    led = Ledger(db)
    try:
        assert all(len(b["seller_gstin"]) == 15 and "*" not in b["seller_gstin"] for b in led.posted_summary(MONTH))
    finally:
        led.close()


def test_check_response_masks_gstins(empty_client, monkeypatch):
    reads_as(monkeypatch, bill=clean_bill())
    body = empty_client.post(f"/bills/check?month={MONTH}", content=PNG)
    assert "*" in body.json()["seller_gstin"] and not FULL_GSTIN.search(body.text)


# --------------------------------------------------------------- /bills/check ----

PNG = b"\x89PNG-not-really"


def clean_bill():
    for p in TRUTH:
        t = json.loads(p.read_text())
        if t["planted_error"] is None and t["kind"] == "purchase":
            return truth_to_bill(t)


def reads_as(monkeypatch, bill=None, error=None):
    def fake(path):
        if error:
            raise error
        return ExtractionResult(bill, "fake-model", 0.1)
    monkeypatch.setattr(api, "extract_bill", fake)


def test_check_rejects_an_empty_body(empty_client):
    r = empty_client.post(f"/bills/check?month={MONTH}", content=b"")
    assert r.status_code == 400 and "empty" in r.json()["detail"]


def test_check_rejects_bytes_that_are_not_an_image_before_any_model_call(empty_client, monkeypatch):
    called = []
    monkeypatch.setattr(llm, "generate", lambda *a, **k: called.append(1))
    r = empty_client.post(f"/bills/check?month={MONTH}", content=b"this is plain text, not a picture")
    assert r.status_code == 400 and "not a readable image" in r.json()["detail"] and not called


def test_check_oversize_upload_is_413(empty_client, monkeypatch):
    monkeypatch.setattr(api, "MAX_UPLOAD_BYTES", 10)
    assert empty_client.post(f"/bills/check?month={MONTH}", content=PNG * 2).status_code == 413


def test_check_a_non_bill_is_422_and_an_ai_outage_is_503(empty_client, monkeypatch):
    reads_as(monkeypatch, error=NotABillError("upload.png does not look like a bill."))
    assert empty_client.post(f"/bills/check?month={MONTH}", content=PNG).status_code == 422
    reads_as(monkeypatch, error=llm.LLMError("The AI service is busy right now."))
    r = empty_client.post(f"/bills/check?month={MONTH}", content=PNG)
    assert r.status_code == 503 and r.headers["retry-after"] == "60"
    reads_as(monkeypatch, error=ExtractError("unreadable"))
    assert empty_client.post(f"/bills/check?month={MONTH}", content=PNG).status_code == 400


def test_check_a_clean_bill_would_post_and_posts_nothing(empty_client, tmp_path, monkeypatch):
    reads_as(monkeypatch, bill=clean_bill())
    r = empty_client.post(f"/bills/check?month={MONTH}", content=PNG)
    assert r.status_code == 200 and r.json()["outcome"] == "would_post" and r.json()["issues"] == []
    assert empty_client.get(f"/months/{MONTH}/summary").json()["posted"] == 0      # nothing was posted


def test_check_flags_a_bill_already_in_the_ledger_as_a_duplicate(client, monkeypatch):
    posted_clean = None
    for p in TRUTH:
        t = json.loads(p.read_text())
        if t["planted_error"] is None and t["kind"] == "purchase":
            posted_clean = truth_to_bill(t)
            break
    reads_as(monkeypatch, bill=posted_clean)
    r = client.post(f"/bills/check?month={MONTH}", content=PNG).json()
    assert r["outcome"] == "would_review" and "duplicate" in [i["code"] for i in r["issues"]]


def test_check_needs_a_valid_month(empty_client):
    assert empty_client.post("/bills/check?month=nope", content=PNG).status_code == 422
