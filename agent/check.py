"""Check ONE bill image without posting it. Shared by the HTTP API and the Streamlit UI.

The bill is read, repaired, validated and compared with the ledger for duplicates, and the result says what
WOULD happen. Nothing is ever posted from here."""
import io
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from agent.run import is_low_confidence
from PIL import Image, UnidentifiedImageError

from tools.extract import ExtractError, extract_bill
from tools.normalize import normalize_bill
from tools.validate import Issue, validate_bill


@dataclass
class BillCheck:
    invoice_no: str
    date: str
    seller_gstin: str
    buyer_gstin: str
    printed_total: float
    confidence: float
    kind: Optional[str]
    repairs: list
    issues: list          # [Issue]
    outcome: str          # "would_post" or "would_review"


def require_image(data: bytes) -> None:
    """Cheap local guard (no AI): reject empty or non-image bytes, so they never cost an AI call."""
    if not data:
        raise ExtractError("The file is empty.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except (UnidentifiedImageError, OSError):
        raise ExtractError("That is not a readable image. Upload a PNG or JPG of a bill.")


def check_bill_bytes(data: bytes, client: dict, month: str,
                     is_duplicate: Optional[Callable[[str, str], bool]] = None,
                     extractor: Callable = extract_bill) -> BillCheck:
    """Raises ExtractError (bad file), NotABillError, or LLMError (AI trouble); the messages are safe to show."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "upload.png"
        path.write_bytes(data)
        result = extractor(path)
    bill = result.bill
    repairs = normalize_bill(bill, client["gstin"])
    validation = validate_bill(bill, client, month, is_duplicate)
    issues = list(validation.issues)
    if is_low_confidence(bill):
        issues.append(Issue("low_confidence", f"Extraction confidence {bill.confidence:.2f} is low."))
    return BillCheck(invoice_no=bill.invoice_no, date=bill.date, seller_gstin=bill.seller_gstin,
                     buyer_gstin=bill.buyer_gstin, printed_total=bill.total, confidence=bill.confidence,
                     kind=validation.kind, repairs=repairs, issues=issues,
                     outcome="would_review" if issues else "would_post")
