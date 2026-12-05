"""Plain-Python checks on an extracted bill. No LLM here: every check is deterministic.

validate_bill() returns a list of Issues. No issues = safe to post. Any issue = human review,
with the issue messages shown as the reason."""
import string
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Optional

from tools import gst_rates
from tools.extract import ExtractedBill

GSTIN_CHARS = string.digits + string.ascii_uppercase
CENT = Decimal("0.01")
TOL = Decimal("0.05")   # rupees: absorbs float noise from the model, not real mistakes


@dataclass
class Issue:
    code: str
    message: str


@dataclass
class ValidationResult:
    issues: list = field(default_factory=list)
    kind: Optional[str] = None            # "purchase" or "sale", worked out from the client's GSTIN
    interstate: Optional[bool] = None

    @property
    def ok(self) -> bool:
        return not self.issues


def D(x) -> Decimal:
    """Float read by the model -> exact Decimal at paise precision."""
    return Decimal(str(round(float(x), 2)))


# ------------------------------------------------------------------ GSTIN ----

def gstin_checksum_char(first14: str) -> str:
    """Standard GSTIN check character: base-36 values, weights 1,2,1,2..., each product
    folded as (quotient + remainder) mod 36, check = (36 - sum mod 36) mod 36."""
    total = 0
    for i, ch in enumerate(first14):
        q, r = divmod(GSTIN_CHARS.index(ch) * (1 if i % 2 == 0 else 2), 36)
        total += q + r
    return GSTIN_CHARS[(36 - total % 36) % 36]


def is_valid_gstin(g: str) -> bool:
    g = g.strip().upper()
    if len(g) != 15 or any(c not in GSTIN_CHARS for c in g):
        return False
    return g[14] == gstin_checksum_char(g[:14])


def check_gstins(bill: ExtractedBill) -> list:
    issues = []
    if not bill.seller_gstin.strip():
        issues.append(Issue("gstin_seller_missing", "Seller GSTIN is missing."))
    elif not is_valid_gstin(bill.seller_gstin):
        issues.append(Issue("gstin_seller_invalid", f"Seller GSTIN {bill.seller_gstin} fails the checksum."))
    # A missing buyer GSTIN is fine (walk-in customer); a present one must be valid.
    if bill.buyer_gstin.strip() and not is_valid_gstin(bill.buyer_gstin):
        issues.append(Issue("gstin_buyer_invalid", f"Buyer GSTIN {bill.buyer_gstin} fails the checksum."))
    return issues


# ------------------------------------------------- direction and states ----

def work_out_direction(bill: ExtractedBill, client: dict) -> tuple:
    """Return (kind, interstate, issues). Purchase = client is the buyer; sale = client is the seller."""
    me = client["gstin"]
    if bill.seller_gstin.strip().upper() == me:
        kind = "sale"
    elif bill.buyer_gstin.strip().upper() == me:
        kind = "purchase"
    else:
        return None, None, [Issue("not_client_bill", "Neither seller nor buyer GSTIN matches the client.")]
    seller_state = bill.seller_gstin.strip()[:2]
    # Walk-in customers have no GSTIN: place of supply is the client's own state.
    buyer_state = bill.buyer_gstin.strip()[:2] or client["state_code"]
    if not (seller_state.isdigit() and buyer_state.isdigit()):
        return kind, bill.igst_total > 0, []       # state unreadable: go by what is printed
    return kind, seller_state != buyer_state, []


# ------------------------------------------------------------------ date ----

def parse_date(text: str) -> Optional[date]:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def check_date(bill: ExtractedBill, month: str) -> list:
    d = parse_date(bill.date)
    if d is None:
        return [Issue("date_unreadable", f"Date '{bill.date}' is not a valid date.")]
    if f"{d.year}-{d.month:02d}" != month:
        return [Issue("date_out_of_month", f"Bill date {d.isoformat()} is outside {month}.")]
    return []


# ----------------------------------------------------------------- slabs ----

def check_slabs(bill: ExtractedBill) -> list:
    d = parse_date(bill.date) or date.today()
    issues, reported = [], set()
    for line in bill.lines:
        rate = line.gst_rate
        if gst_rates.is_current_slab(rate):
            # A real slab, but is it the right one for this item? The rate table is verified against the
            # official chart through Olostep (tools/verify_rates.py). Unknown items are not judged.
            expected = gst_rates.lookup_slab(line.item_name)
            if expected is not None and expected != rate:
                issues.append(Issue("rate_mismatch", f"{line.item_name} is {expected}% in the verified rate table, "
                                                     f"but the bill charges {rate}%."))
            continue
        if rate in reported:
            continue
        if gst_rates.is_retired_slab(rate, d):
            code, why = "old_rate", f"{rate}% GST was abolished on 22 Sep 2025 ({line.item_name})."
        elif rate in gst_rates.load_rates()["retired_slabs"]:
            continue            # 12%/28% on a bill dated BEFORE the change is legitimate
        else:
            code, why = "invalid_slab", f"{rate}% is not a GST slab ({line.item_name})."
        reported.add(rate)
        issues.append(Issue(code, why))
    return issues


# ------------------------------------------------------------ arithmetic ----

def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def tax_for_lines(lines: list, interstate: bool) -> dict:
    """Tax per head from [(amount, slab_percent), ...], rounded per line like an invoice."""
    cgst = sgst = igst = Decimal("0")
    for amount, slab in lines:
        if interstate:
            igst += money(amount * slab / 100)
        else:
            half = money(amount * Decimal(slab) / 200)
            cgst, sgst = cgst + half, sgst + half
    return {"cgst": cgst, "sgst": sgst, "igst": igst}


def recompute_tax(bill: ExtractedBill, interstate: bool) -> dict:
    return tax_for_lines([(D(l.amount), l.gst_rate) for l in bill.lines], interstate)


def check_arithmetic(bill: ExtractedBill, interstate: bool) -> list:
    issues = []
    for l in bill.lines:
        if abs(D(l.qty) * D(l.rate) - D(l.amount)) > Decimal("0.02") + D(l.qty) * Decimal("0.005"):
            issues.append(Issue("line_amount_mismatch", f"{l.item_name}: qty x rate does not equal the amount."))
    taxable = sum((D(l.amount) for l in bill.lines), Decimal("0"))
    if abs(taxable - D(bill.taxable_total)) > TOL:
        issues.append(Issue("taxable_total_mismatch",
                            f"Lines add up to {taxable} but the bill shows taxable value {bill.taxable_total}."))
    # Right tax heads for the supply type (CGST+SGST inside the state, IGST across states).
    if interstate and (bill.cgst_total or bill.sgst_total):
        issues.append(Issue("tax_head_mismatch", "Inter-state bill shows CGST/SGST; it should show IGST only."))
    if not interstate and bill.igst_total:
        issues.append(Issue("tax_head_mismatch", "Intra-state bill shows IGST; it should show CGST+SGST."))
    expected = recompute_tax(bill, interstate)
    printed = {"cgst": D(bill.cgst_total), "sgst": D(bill.sgst_total), "igst": D(bill.igst_total)}
    for head in ("cgst", "sgst", "igst"):
        if abs(expected[head] - printed[head]) > TOL and not any(i.code == "tax_head_mismatch" for i in issues):
            issues.append(Issue("tax_mismatch",
                                f"{head.upper()} should be {expected[head]} from the lines but the bill shows {printed[head]}."))
    # Grand total must equal taxable + tax + round-off, and round-off is at most 50 paise.
    parts = taxable + sum(printed.values()) + D(bill.round_off)
    if abs(D(bill.total) - parts) > TOL or abs(D(bill.round_off)) > Decimal("0.50"):
        issues.append(Issue("total_mismatch", f"Printed total {bill.total} but the parts add up to {parts}."))
    return issues


# ------------------------------------------------------------ the whole lot ----

def validate_bill(bill: ExtractedBill, client: dict, month: str,
                  is_duplicate: Optional[Callable[[str, str], bool]] = None) -> ValidationResult:
    """Run every check. `is_duplicate(seller_gstin, invoice_no)` asks the ledger/review queue."""
    result = ValidationResult()
    result.issues += check_gstins(bill)
    result.kind, result.interstate, direction_issues = work_out_direction(bill, client)
    result.issues += direction_issues
    result.issues += check_date(bill, month)
    result.issues += check_slabs(bill)
    if not bill.invoice_no.strip():
        result.issues.append(Issue("invoice_no_missing", "Invoice number is missing."))
    if result.interstate is not None:
        result.issues += check_arithmetic(bill, result.interstate)
    if is_duplicate and bill.invoice_no.strip() and is_duplicate(bill.seller_gstin.strip().upper(), bill.invoice_no.strip()):
        result.issues.append(Issue("duplicate", f"Invoice {bill.invoice_no} from this seller was already processed."))
    return result
