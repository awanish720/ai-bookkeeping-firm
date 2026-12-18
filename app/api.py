"""HTTP API for the AI bookkeeping firm.   uvicorn app.api:app --port 8000   (docs at /docs)

Read the GST draft and the review queue, approve or reject flagged bills, and check one bill image
without posting it. The agent prepares; it never files: no endpoint sends anything to a tax portal.

Safety: set API_KEY in the environment and EVERY route (GET and POST) needs the header
X-API-Key: <that value>. Without API_KEY the API is open, which is fine on a laptop and NOT fine on the
internet. Whatever the key, GSTINs in responses are masked (first 2 and last 3 characters shown).
Only the interactive docs pages (/docs, /redoc, /openapi.json) stay open: they hold no data."""
import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Path as PathParam, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agent import check, gst, llm
from tools import correct
from tools.extract import ExtractError, ExtractedBill, NotABillError, extract_bill
from tools.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024



def mask_gstin(g: str) -> str:
    """'27AABCU9603R1ZX' -> '27**********1ZX': first 2 (the state code) and last 3 characters stay visible."""
    g = g.strip()
    return g if len(g) <= 5 else g[:2] + "*" * (len(g) - 5) + g[-3:]


# A GSTIN-shaped token inside free text (e.g. "Seller GSTIN 27AAB... fails the checksum").
GSTIN_IN_TEXT = re.compile(r"(?<![0-9A-Za-z])\d{2}[0-9A-Za-z]{13}(?![0-9A-Za-z])")


def mask_gstins(value):
    """Mask every GSTIN in a JSON-ready value: any field whose name contains 'gstin' (even a misread one of the
    wrong length), and any GSTIN-shaped token inside a text message."""
    if isinstance(value, dict):
        if "gstin" in str(value.get("field", "")).lower():            # a change record: {"field": "seller_gstin", "original": ...}
            return {k: mask_gstin(v) if k in ("original", "corrected") and isinstance(v, str) else mask_gstins(v)
                    for k, v in value.items()}
        return {k: mask_gstin(v) if "gstin" in str(k).lower() and isinstance(v, str) else mask_gstins(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [mask_gstins(v) for v in value]
    if isinstance(value, str):
        return GSTIN_IN_TEXT.sub(lambda m: mask_gstin(m.group(0)), value)
    return value


class MaskedJSONResponse(JSONResponse):
    """Every normal response passes through here, so no route can forget to mask."""
    def render(self, content) -> bytes:
        return super().render(mask_gstins(content))


def require_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    expected = os.getenv("API_KEY")
    if expected and not (x_api_key and secrets.compare_digest(x_api_key, expected)):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key header.")


# The key guards EVERY route, reads included (the dependency is on the app, so a new route cannot miss it).
app = FastAPI(title="AI Bookkeeping Firm API", version="1.1.0", default_response_class=MaskedJSONResponse,
              dependencies=[Depends(require_key)],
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


class LineCorrection(BaseModel):
    model_config = {"extra": "forbid"}
    index: int
    item_name: Optional[str] = None
    qty: Optional[float] = None
    unit: Optional[str] = None
    rate: Optional[float] = None
    gst_rate: Optional[int] = None
    amount: Optional[float] = None


class Corrections(BaseModel):
    """What the reviewer READ off the bill. Totals and tax are not here: they are recalculated, and sending
    them is an error."""
    model_config = {"extra": "forbid"}
    invoice_no: Optional[str] = None
    date: Optional[str] = None
    seller_name: Optional[str] = None
    seller_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    lines: list[LineCorrection] = []


class Decision(BaseModel):
    id: int
    status: str
    posted_bill_id: Optional[int] = None
    message: str
    changes: list[dict] = []              # field-by-field: original, corrected, derived (recalculated)
    remaining_issues: list[Issue] = []    # checks the corrected bill still fails (shown, not blocking)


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


@app.get("/months/{month}/edits", tags=["review"])
def edits(month: str = Month) -> list:
    """Bills approved with corrections: the original and the corrected version, and what changed."""
    with open_ledger() as ledger:
        return ledger.edits(month)


@app.get("/months/{month}/audit", tags=["review"])
def audit_log(month: str = Month, image: Optional[str] = None) -> list:
    """Every change of state for the month, oldest first: posted, queued, approved, rejected, failed, ..."""
    with open_ledger() as ledger:
        return ledger.audit_entries(month, image)


# ---------------------------------------------------------- decision routes ----

@app.post("/review/{review_id}/approve", response_model=Decision, tags=["review"])
def approve(review_id: int, corrections: Optional[Corrections] = Body(default=None)) -> Decision:
    """Accept a flagged bill and post it. With no body: exactly as printed. With a JSON body of corrections
    (header fields and/or per-line fields by index): the reviewer's values are applied, GST and totals are
    RECALCULATED, the corrected bill is posted, and both the original and the corrected versions are kept
    (GET /months/{month}/edits) with an entry in the audit log."""
    fixes = corrections.model_dump(exclude_none=True) if corrections else {}
    fixes["lines"] = [{k: v for k, v in l.items() if v is not None} for l in fixes.get("lines", [])]
    if not fixes["lines"]:
        fixes.pop("lines")
    with open_ledger() as ledger:
        row = ledger.db.execute("SELECT run_month, payload, status FROM review_queue WHERE id = ?", (review_id,)).fetchone()
        change = None
        try:
            if fixes and row and row[2] == "pending":
                change = correct.apply_corrections(ExtractedBill.model_validate_json(row[1]), fixes, client_profile(), row[0])
            bill_id = ledger.approve_review(review_id, actor="api", correction=change)
        except correct.CorrectionError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except ValueError as e:
            message = str(e)
            code = 404 if "not waiting" in message else 409 if "double count" in message else 422
            raise HTTPException(status_code=code, detail=message)
    if change:
        return Decision(id=review_id, status="approved", posted_bill_id=bill_id, changes=change["changes"],
                        remaining_issues=[Issue(code=i.code, message=i.message) for i in change["remaining_issues"]],
                        message="Posted with your corrections. GST and totals were recalculated; the original reading is kept.")
    return Decision(id=review_id, status="approved", posted_bill_id=bill_id,
                    message="Posted to the ledger. The draft now includes this bill as printed.")


@app.post("/review/{review_id}/reject", response_model=Decision, tags=["review"])
def reject(review_id: int) -> Decision:
    """Keep a flagged bill out of the figures."""
    with open_ledger() as ledger:
        try:
            ledger.reject_review(review_id, actor="api")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    return Decision(id=review_id, status="rejected", message="Rejected. The bill stays out of the figures.")


# ------------------------------------------------------------- check a bill ----

@app.post("/bills/check", response_model=BillCheck, tags=["bills"])
async def check_bill(request: Request, month: str = Query(..., pattern=MONTH_PATTERN)) -> BillCheck:
    """Send raw image bytes (Content-Type: image/png or image/jpeg). The bill is read and validated and the
    result is returned; NOTHING is posted. Empty files, non-images and non-bills get a clear 4xx error."""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="The request body is empty. Send the bill image bytes.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The image is larger than 10 MB.")
    client = client_profile()
    try:
        with open_ledger() as ledger:
            found = check.check_bill_bytes(data, client, month, ledger.is_duplicate, extractor=extract_bill)
    except NotABillError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ExtractError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except llm.LLMError as e:
        raise HTTPException(status_code=503, detail=str(e), headers={"Retry-After": "60"})
    return BillCheck(invoice_no=found.invoice_no, date=found.date, seller_gstin=found.seller_gstin,
                     buyer_gstin=found.buyer_gstin, printed_total=found.printed_total,
                     confidence=found.confidence, kind=found.kind, repairs=found.repairs,
                     issues=[Issue(code=i.code, message=i.message) for i in found.issues],
                     outcome=found.outcome)
