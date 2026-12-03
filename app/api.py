"""HTTP API for the AI bookkeeping firm.   uvicorn app.api:app --port 8000   (docs at /docs)

Read the GST draft and the review queue, approve or reject flagged bills, and check one bill image
without posting it. The agent prepares; it never files: no endpoint sends anything to a tax portal.

Safety: set API_KEY in the environment and every POST needs the header  X-API-Key: <that value>.
Without API_KEY the API is open, which is fine on a laptop and NOT fine on the internet."""
import json
import os
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Path as PathParam, Query, Request
from pydantic import BaseModel

from agent import gst, llm
from agent.run import is_low_confidence
from tools.extract import ExtractError, NotABillError, extract_bill
from tools.ledger import Ledger
from tools.normalize import normalize_bill
from tools.validate import validate_bill

ROOT = Path(__file__).resolve().parent.parent
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

app = FastAPI(title="AI Bookkeeping Firm API", version="1.0.0",
              description="Prepares GST drafts from bill images. A human approves; nothing is ever filed.")

Month = PathParam(..., pattern=MONTH_PATTERN, description="YYYY-MM, e.g. 2026-11")


def client_profile() -> dict:
    return json.loads((ROOT / "data" / "client.json").read_text())


@contextmanager
def open_ledger():
    """A ledger opened and closed inside one request, in the thread that uses it (SQLite requires that)."""
    ledger = Ledger()
    try:
        yield ledger
    finally:
        ledger.close()


def require_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    expected = os.getenv("API_KEY")
    if expected and not (x_api_key and secrets.compare_digest(x_api_key, expected)):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key header.")


# ---------------------------------------------------------------- models ----

class Issue(BaseModel):
    code: str
    message: str


class ReviewItem(BaseModel):
    id: int
    image: str
    kind: Optional[str]
    codes: list[str]
    reasons: list[str]
    invoice_no: str
    date: str
    seller_name: str
    buyer_name: str
    printed_total: float
    confidence: float
    treatment_in_draft: str
    treatment_note: str


class Decision(BaseModel):
    id: int
    status: str
    posted_bill_id: Optional[int] = None
    message: str


class PostedBill(BaseModel):
    id: int
    image: str
    kind: str
    invoice_no: str
    date: str
    seller_name: str
    seller_gstin: str
    buyer_name: str
    buyer_gstin: str
    total: str


class BillCheck(BaseModel):
    invoice_no: str
    date: str
    seller_gstin: str
    buyer_gstin: str
    printed_total: float
    confidence: float
    kind: Optional[str]
    repairs: list[str]
    issues: list[Issue]
    outcome: str          # "would_post" or "would_review"; nothing is posted either way


# ------------------------------------------------------------- read routes ----

@app.get("/health", tags=["status"])
def health() -> dict:
    return {"status": "ok", "service": "ai-bookkeeping-firm", "client": client_profile()["name"], "files_nothing": True}


@app.get("/months/{month}/summary", tags=["ledger"])
def month_summary(month: str = Month) -> dict:
    with open_ledger() as ledger:
        counts = ledger.counts(month)
        return {"month": month, "posted": counts["posted"], "pending_review": len(ledger.review_items(month)),
                "decided": len(ledger.decided_reviews(month)), "failed": counts["failed"]}


@app.get("/months/{month}/draft", tags=["gst"])
def month_draft(month: str = Month) -> dict:
    """The GSTR-3B-style draft. Always labelled 'Draft for accountant approval'; never filed."""
    with open_ledger() as ledger:
        return gst.compute_draft(ledger, month, client_profile())


@app.get("/months/{month}/bills", response_model=list[PostedBill], tags=["ledger"])
def posted_bills(month: str = Month) -> list:
    with open_ledger() as ledger:
        return ledger.posted_summary(month)


@app.get("/months/{month}/review", response_model=list[ReviewItem], tags=["review"])
def review_queue(month: str = Month) -> list:
    """Bills waiting for a human, with why they were flagged and how the draft treats them now."""
    client = client_profile()
    out = []
    with open_ledger() as ledger:
        for item in ledger.review_items(month):
            bill = json.loads(item["payload"])
            entry = gst.classify_review(item, client)
            out.append(ReviewItem(
                id=item["id"], image=item["image"], kind=item["kind"], codes=item["codes"],
                reasons=item["reasons"], invoice_no=bill["invoice_no"], date=bill["date"],
                seller_name=bill["seller_name"], buyer_name=bill["buyer_name"], printed_total=bill["total"],
                confidence=bill["confidence"], treatment_in_draft=entry.treatment, treatment_note=entry.note))
    return out


# ---------------------------------------------------------- decision routes ----

@app.post("/review/{review_id}/approve", response_model=Decision, tags=["review"], dependencies=[Depends(require_key)])
def approve(review_id: int) -> Decision:
    """Accept a flagged bill exactly as printed and post it to the ledger."""
    with open_ledger() as ledger:
        try:
            bill_id = ledger.approve_review(review_id)
        except ValueError as e:
            message = str(e)
            code = 404 if "not waiting" in message else 409 if "double count" in message else 422
            raise HTTPException(status_code=code, detail=message)
    return Decision(id=review_id, status="approved", posted_bill_id=bill_id,
                    message="Posted to the ledger. The draft now includes this bill as printed.")


@app.post("/review/{review_id}/reject", response_model=Decision, tags=["review"], dependencies=[Depends(require_key)])
def reject(review_id: int) -> Decision:
    """Keep a flagged bill out of the figures."""
    with open_ledger() as ledger:
        try:
            ledger.reject_review(review_id)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    return Decision(id=review_id, status="rejected", message="Rejected. The bill stays out of the figures.")


# ------------------------------------------------------------- check a bill ----

@app.post("/bills/check", response_model=BillCheck, tags=["bills"], dependencies=[Depends(require_key)])
async def check_bill(request: Request, month: str = Query(..., pattern=MONTH_PATTERN)) -> BillCheck:
    """Send raw image bytes (Content-Type: image/png or image/jpeg). The bill is read and validated and the
    result is returned; NOTHING is posted. Empty files, non-images and non-bills get a clear 4xx error."""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="The request body is empty. Send the bill image bytes.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The image is larger than 10 MB.")
    client = client_profile()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "upload.png"
        path.write_bytes(data)
        try:
            result = extract_bill(path)
        except NotABillError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except ExtractError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except llm.LLMError as e:
            raise HTTPException(status_code=503, detail=str(e), headers={"Retry-After": "60"})
    bill = result.bill
    repairs = normalize_bill(bill, client["gstin"])
    with open_ledger() as ledger:
        validation = validate_bill(bill, client, month, ledger.is_duplicate)
    issues = [Issue(code=i.code, message=i.message) for i in validation.issues]
    if is_low_confidence(bill):
        issues.append(Issue(code="low_confidence", message=f"Extraction confidence {bill.confidence:.2f} is low."))
    return BillCheck(invoice_no=bill.invoice_no, date=bill.date, seller_gstin=bill.seller_gstin,
                     buyer_gstin=bill.buyer_gstin, printed_total=bill.total, confidence=bill.confidence,
                     kind=validation.kind, repairs=repairs, issues=issues,
                     outcome="would_review" if issues else "would_post")
