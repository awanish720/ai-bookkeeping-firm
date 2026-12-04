"""Read one bill image with Gemini vision and return validated structured data.

The model only READS: it copies what is printed, even if the print is wrong. All checks
and all arithmetic happen later in plain Python (tools/validate.py)."""
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, ValidationError
from google.genai import types

from agent import llm


class ExtractError(Exception):
    """The file could not be turned into a bill. The message is safe to show a user."""


class NotABillError(ExtractError):
    pass


class CacheMiss(ExtractError):
    """cache_only mode: there is no saved reading for this image, and we must not call the AI."""


class ExtractedLine(BaseModel):
    item_name: str
    qty: float
    unit: str = ""
    rate: float = Field(description="price per unit before GST, as printed")
    gst_rate: int = Field(description="integer GST percent printed in the GST column")
    amount: float = Field(description="line amount before GST, as printed")


class ExtractedBill(BaseModel):
    is_bill: bool = Field(description="false if the image is not a tax invoice / bill")
    invoice_no: str
    date: str = Field(description="invoice date as YYYY-MM-DD")
    seller_name: str
    seller_gstin: str
    buyer_name: str
    buyer_gstin: str = Field(description="empty string if the bill shows no buyer GSTIN")
    lines: list[ExtractedLine]
    taxable_total: float
    cgst_total: float
    sgst_total: float
    igst_total: float
    round_off: float = Field(description="signed, e.g. -0.46 or +0.16")
    total: float = Field(description="grand total exactly as printed")
    confidence: float = Field(description="0 to 1: how sure you are EVERY field above is read correctly")
    unclear_fields: list[str] = Field(description="names of fields that are hard to read")


SYSTEM_PROMPT = """You read printed Indian GST tax invoices (bills) from images.
Copy every value EXACTLY as printed. Never correct, recompute or guess: if the printed
total or tax rate looks wrong, return it as printed. The image may be blurry or rotated;
read it if you can. If a field is unreadable use an empty string or 0, add the field name
to unclear_fields and lower confidence. Dates print as DD-MM-YYYY; return YYYY-MM-DD.
A GSTIN is exactly 15 characters: 2 digits, 5 letters, 4 digits, 1 letter, 1 letter or digit,
the letter Z, then 1 check character. Copy it character by character and count them; use that
pattern to tell the letter O from the digit 0 and the letter I from the digit 1.
If the image is not a bill, set is_bill to false and leave the other fields empty."""


@dataclass
class ExtractionResult:
    bill: ExtractedBill
    model: str
    duration_s: float
    from_cache: bool = False


CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache"
# Changes whenever the prompt or the output schema changes, so old cached answers are not reused.
PROMPT_VERSION = hashlib.sha256(
    (SYSTEM_PROMPT + json.dumps(ExtractedBill.model_json_schema(), sort_keys=True)).encode()).hexdigest()[:12]


def _load_image_bytes(path: Path) -> tuple:
    """Guardrail: only send real, non-empty images to the model."""
    if not path.exists():
        raise ExtractError(f"File not found: {path.name}")
    data = path.read_bytes()
    if not data:
        raise ExtractError(f"{path.name} is an empty file.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
            mime = Image.MIME.get(img.format, "image/png")
    except (UnidentifiedImageError, OSError):
        raise ExtractError(f"{path.name} is not a readable image.")
    return data, mime


def enhance_image_bytes(data: bytes) -> bytes:
    """A 'second look' copy of a bill image: 2x larger, contrast stretched, edges sharpened.
    Helps with blur and small print; costs nothing but one more read."""
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.autocontrast(img.convert("RGB"), cutoff=1)
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
        img = img.filter(ImageFilter.UnsharpMask(radius=3, percent=250, threshold=2))
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()


def extract_bill(path, enhanced: bool = False, main_only: bool = False) -> ExtractionResult:
    path = Path(path)
    data, mime = _load_image_bytes(path)
    if enhanced:
        data, mime = enhance_image_bytes(data), "image/png"
    result = llm.generate(
        [types.Part.from_bytes(data=data, mime_type=mime), "Extract this bill."],
        schema=ExtractedBill, system=SYSTEM_PROMPT, main_only=main_only)
    bill = result.parsed
    if not isinstance(bill, ExtractedBill):       # SDK could not parse: try the raw text
        try:
            bill = ExtractedBill.model_validate_json(result.text)
        except ValidationError:
            raise ExtractError(f"Could not understand the AI's answer for {path.name}.")
    if not bill.is_bill:
        raise NotABillError(f"{path.name} does not look like a bill.")
    return ExtractionResult(bill, result.model, result.duration_s)


def extract_bill_cached(path, cache_dir: Path = CACHE_DIR, enhanced: bool = False,
                        main_only: bool = False, cache_only: bool = False) -> ExtractionResult:
    """Like extract_bill, but saves each answer to disk and reuses it on reruns.
    A cached answer is used only if the image bytes AND the prompt version still match.
    Failures are never cached. Cached answers hold the model's raw reading (before any repair)."""
    path = Path(path)
    variant = ("." + "enhanced" if enhanced else "") + ("." + "opinion" if main_only else "")
    cache_file = Path(cache_dir) / f"{path.stem}{variant}.json"
    image_hash = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
    if cache_file.exists() and image_hash:
        try:
            saved = json.loads(cache_file.read_text())
            if saved["image_sha256"] == image_hash and saved["prompt_version"] == PROMPT_VERSION:
                return ExtractionResult(ExtractedBill.model_validate(saved["bill"]), saved["model"],
                                        saved["duration_s"], from_cache=True)
        except (ValueError, KeyError):
            pass                                  # unreadable cache entry: just read the bill again
    if cache_only:
        raise CacheMiss(f"No saved reading for {path.name} (cache-only mode never calls the AI).")
    result = extract_bill(path, enhanced=enhanced, main_only=main_only)
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps({
        "image": path.name, "image_sha256": image_hash, "prompt_version": PROMPT_VERSION,
        "model": result.model, "duration_s": round(result.duration_s, 2),
        "extracted_at": datetime.now().isoformat(timespec="seconds"),
        "bill": result.bill.model_dump()}, indent=2) + "\n")
    return result
