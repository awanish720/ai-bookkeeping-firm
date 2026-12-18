"""Edit-then-approve: a reviewer corrects fields of a flagged bill, and the money is recalculated in plain Python.

The reviewer types only what they READ off the bill (names, GSTINs, date, invoice no, and per line: item, qty, rate,
GST %, amount). Everything derived (taxable value, CGST/SGST/IGST, round-off, grand total) is recomputed here, never
typed and never asked of the AI. The result keeps both versions: the original reading stays in the review queue and
the correction is stored beside it (table review_edits) with a field-by-field list of what changed."""
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from pydantic import ValidationError

from tools.extract import ExtractedBill
from tools.validate import D, Issue, recompute_tax, validate_bill, work_out_direction

HEADER_FIELDS = ("invoice_no", "date", "seller_name", "seller_gstin", "buyer_name", "buyer_gstin")
LINE_FIELDS = ("item_name", "qty", "unit", "rate", "gst_rate", "amount")
DERIVED_FIELDS = ("taxable_total", "cgst_total", "sgst_total", "igst_total", "round_off", "total")


class CorrectionError(ValueError):
    """The correction cannot be applied. The message is safe to show the reviewer."""


def _num(x) -> float:
    return float(D(x))


def apply_corrections(original: ExtractedBill, corrections: dict, client: dict, month: str) -> dict:
    """corrections = {"invoice_no": "...", "seller_gstin": "...", "lines": [{"index": 0, "qty": 3}, ...]}.
    Only the fields present are changed. Returns {"bill", "kind", "changes", "remaining_issues"}."""
    unknown = set(corrections) - set(HEADER_FIELDS) - {"lines"}
    if unknown:
        raise CorrectionError(f"These fields cannot be corrected: {', '.join(sorted(unknown))}. "
                              f"Totals and tax are recalculated, not typed.")
    data = original.model_dump()
    for name in HEADER_FIELDS:
        if name in corrections:
            value = str(corrections[name]).strip()
            data[name] = value.upper() if name.endswith("gstin") else value

    touched_amount = set()
    for edit in corrections.get("lines") or []:
        i = edit.get("index")
        if not isinstance(i, int) or not 0 <= i < len(data["lines"]):
            raise CorrectionError(f"There is no line number {i}.")
        bad = set(edit) - set(LINE_FIELDS) - {"index"}
        if bad:
            raise CorrectionError(f"Line {i}: these fields cannot be corrected: {', '.join(sorted(bad))}.")
        line = data["lines"][i]
        line.update({k: v for k, v in edit.items() if k != "index"})
        # qty or rate changed but the amount was not: the amount follows (qty x rate), as printed bills do.
        if ("qty" in edit or "rate" in edit) and "amount" not in edit:
            line["amount"] = _num(D(line["qty"]) * D(line["rate"]))
            touched_amount.add(i)

    try:
        draft = ExtractedBill.model_validate(data)
    except ValidationError as e:
        raise CorrectionError("A corrected value has the wrong type (numbers must be numbers): "
                              + "; ".join(f"{'.'.join(map(str, err['loc']))}" for err in e.errors()))
    if draft.date and len(draft.date) != 10:
        raise CorrectionError("The date must be written YYYY-MM-DD.")

    # Direction and place of supply come from the corrected GSTINs; they decide CGST+SGST versus IGST.
    kind, interstate, direction_issues = work_out_direction(draft, client)
    if kind is None:
        raise CorrectionError("After the correction neither GSTIN is the client's, so it is still unclear whether "
                              "this is a purchase or a sale. Correct the seller or buyer GSTIN, or reject the bill.")

    # Recalculate every derived figure.
    taxable = sum((D(l.amount) for l in draft.lines), Decimal("0"))
    tax = recompute_tax(draft, interstate)
    exact = taxable + sum(tax.values())
    rounded = exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP)      # bills round to the nearest rupee
    draft.taxable_total, draft.cgst_total, draft.sgst_total, draft.igst_total = (
        _num(taxable), _num(tax["cgst"]), _num(tax["sgst"]), _num(tax["igst"]))
    draft.round_off, draft.total = _num(rounded - exact), _num(rounded)

    changes = _diff(original, draft, touched_amount)
    if not any(not c["derived"] for c in changes):          # only recalculated figures differ: the reviewer typed nothing
        raise CorrectionError("Nothing was changed. Use plain Approve to accept the bill as printed.")
    # The reviewer is the authority, so remaining problems are shown as warnings, not blockers. (A duplicate is
    # not checked here: the ledger's unique index refuses to double-post.)
    remaining = [Issue(i.code, i.message) for i in validate_bill(draft, client, month).issues]
    return {"bill": draft, "kind": kind, "changes": changes, "remaining_issues": remaining}


def _diff(before: ExtractedBill, after: ExtractedBill, auto_amounts: set) -> list:
    """Every field whose value differs, as {"field", "original", "corrected", "derived"}. Derived = recalculated."""
    out = []
    for name in HEADER_FIELDS:
        if getattr(before, name) != getattr(after, name):
            out.append({"field": name, "original": getattr(before, name), "corrected": getattr(after, name), "derived": False})
    for i, (b, a) in enumerate(zip(before.lines, after.lines)):
        for name in LINE_FIELDS:
            if getattr(b, name) != getattr(a, name):
                out.append({"field": f"lines[{i}].{name}", "original": getattr(b, name), "corrected": getattr(a, name),
                            "derived": name == "amount" and i in auto_amounts})
    for name in DERIVED_FIELDS:
        if abs(getattr(before, name) - getattr(after, name)) > 0.004:
            out.append({"field": name, "original": getattr(before, name), "corrected": getattr(after, name), "derived": True})
    return out
