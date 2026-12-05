"""GST engine: turns the ledger and review queue into a GSTR-3B-style DRAFT.

Plain Python, no LLM: every figure is exact Decimal arithmetic. The draft is always labelled
"Draft for accountant approval". The agent prepares; it never files.

How each bill is treated (the rule in SPEC.md, 'Expected GST payable'):
  posted sale                         -> output tax
  posted purchase                     -> eligible input credit (ITC)
  review: duplicate                   -> excluded (the original counts once)
  review: purchase, bad GSTIN or wrong slab -> credit ON HOLD (shown, not netted)
  review: only the total/arithmetic is wrong -> counted at the recomputed line-item amounts
  review: sale charging a wrong slab  -> output tax at the CORRECT slab (old 12%/28%, or wrong for the item)
  review: anything else               -> NOT in the figures; listed as pending a human
"""
import argparse
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Optional

from tools import gst_rates
from tools.extract import ExtractedBill
from tools.ledger import Ledger
from tools.validate import D, tax_for_lines, work_out_direction

ROOT = Path(__file__).resolve().parent.parent
HEADS = ("cgst", "sgst", "igst")
LABEL = "Draft for accountant approval"

ARITHMETIC_CODES = {"total_mismatch", "taxable_total_mismatch", "tax_mismatch", "line_amount_mismatch"}
HOLD_CODES = {"gstin_seller_invalid", "gstin_seller_missing", "old_rate", "invalid_slab", "rate_mismatch"}
RATE_CODES = {"old_rate", "rate_mismatch"}     # wrong slab on the bill: amounts use the verified slab


@dataclass
class Entry:
    """One bill's contribution to the draft."""
    image: str
    kind: str
    treatment: str        # output | input | input_on_hold | excluded | unresolved
    taxable: Decimal
    tax: dict             # {"cgst": Decimal, "sgst": ..., "igst": ...}
    note: str


ZERO = {h: Decimal("0") for h in HEADS}


def _interstate(seller_gstin: str, buyer_gstin: str, client: dict) -> bool:
    """Same rule as the validator: compare state codes; walk-ins count as the client's state."""
    seller_state = seller_gstin.strip()[:2]
    buyer_state = buyer_gstin.strip()[:2] or client["state_code"]
    return seller_state != buyer_state


def classify_posted(row: dict, client: dict) -> Entry:
    """A posted bill passed every check, so it simply counts: sale = output, purchase = input."""
    interstate = _interstate(row["seller_gstin"], row["buyer_gstin"], client)
    tax = tax_for_lines(row["lines"], interstate)
    taxable = sum((a for a, _ in row["lines"]), Decimal("0"))
    treatment = "output" if row["kind"] == "sale" else "input"
    return Entry(row["image"], row["kind"], treatment, taxable, tax, "posted")


def classify_review(item: dict, client: dict) -> Entry:
    """Decide how a flagged bill enters the draft, from its reason codes."""
    codes, image, kind = set(item["codes"]), item["image"], item["kind"]
    unresolved = lambda why: Entry(image, kind or "?", "unresolved", Decimal("0"), dict(ZERO), why)

    if "duplicate" in codes:
        return Entry(image, kind or "?", "excluded", Decimal("0"), dict(ZERO), "duplicate: counts once")
    if kind not in ("purchase", "sale"):
        return unresolved("could not tell whether this is a purchase or a sale")

    bill = ExtractedBill.model_validate_json(item["payload"])
    # Lines with a wrong slab (an abolished one, or the wrong current one for the item) get their CORRECT slab
    # from the rate table, which is verified against the official chart through Olostep.
    lines = []
    for line in bill.lines:
        slab = line.gst_rate
        if "old_rate" in codes and slab in gst_rates.load_rates()["retired_slabs"]:
            slab = gst_rates.lookup_slab(line.item_name)
            if slab is None:
                return unresolved(f"correct rate for '{line.item_name}' is not in the rate table")
        elif "rate_mismatch" in codes and gst_rates.lookup_slab(line.item_name) is not None:
            slab = gst_rates.lookup_slab(line.item_name)
        lines.append((D(line.amount), slab))
    interstate = _interstate(bill.seller_gstin, bill.buyer_gstin, client)
    tax = tax_for_lines(lines, interstate)
    taxable = sum((a for a, _ in lines), Decimal("0"))

    if kind == "purchase" and codes & HOLD_CODES:
        return Entry(image, kind, "input_on_hold", taxable, tax, "credit held for review: " + ", ".join(sorted(codes)))
    if codes <= ARITHMETIC_CODES | RATE_CODES:
        treatment = "output" if kind == "sale" else "input"
        return Entry(image, kind, treatment, taxable, tax, "counted at corrected amounts, flagged: " + ", ".join(sorted(codes)))
    return unresolved("needs a human: " + ", ".join(sorted(codes)))


UTILISATION_ORDER = (("igst", ("igst", "cgst", "sgst")),   # IGST credit: IGST, then CGST, then SGST
                     ("cgst", ("cgst", "igst")),           # CGST credit: CGST, then IGST
                     ("sgst", ("sgst", "igst")))           # SGST credit: SGST, then IGST (never CGST)


def utilise(output: dict, credit: dict) -> tuple:
    """Set input credit against output tax in the order the GST rules require.
    Returns (cash payable per head, unused credit per head, used[credit_head][tax_head])."""
    out, cr = dict(output), dict(credit)
    used = {h: {t: Decimal("0") for t in HEADS} for h in HEADS}
    for credit_head, targets in UTILISATION_ORDER:
        for target in targets:
            amount = min(cr[credit_head], out[target])
            cr[credit_head] -= amount
            out[target] -= amount
            used[credit_head][target] += amount
    return out, cr, used


def _sum(entries: list, treatment: str) -> dict:
    chosen = [e for e in entries if e.treatment == treatment]
    return {h: sum((e.tax[h] for e in chosen), Decimal("0")) for h in HEADS}


def compute_draft(ledger: Ledger, month: str, client: dict, include_review: bool = True) -> dict:
    """include_review=False gives the figures from auto-processed (posted) bills only."""
    entries = [classify_posted(r, client) for r in ledger.posted_bills(month)]
    if include_review:
        entries += [classify_review(i, client) for i in ledger.review_items(month)]

    output, eligible, on_hold = _sum(entries, "output"), _sum(entries, "input"), _sum(entries, "input_on_hold")
    payable, carry, used = utilise(output, eligible)
    with_hold = {h: eligible[h] + on_hold[h] for h in HEADS}
    payable_if_approved, carry_if_approved, _ = utilise(output, with_hold)
    taxable_sales = sum((e.taxable for e in entries if e.treatment == "output"), Decimal("0"))
    count = lambda t: sum(1 for e in entries if e.treatment == t)
    money = lambda d: {h: f"{v:.2f}" for h, v in d.items()}
    return {
        "label": LABEL,
        "month": month,
        "client": client["name"],
        "client_gstin": client["gstin"],
        "outward_taxable_value": f"{taxable_sales:.2f}",
        "output_tax": money(output),
        "itc_eligible": money(eligible),
        "itc_on_hold": money(on_hold),
        "net_payable": money(payable),
        "credit_carried_forward": money(carry),
        "itc_utilised": {c: money(used[c]) for c in HEADS},
        "net_if_held_credit_approved": money(payable_if_approved),
        "bill_counts": {"sales": count("output"), "purchases": count("input"),
                        "credit_on_hold": count("input_on_hold"), "duplicates_excluded": count("excluded"),
                        "pending_not_in_figures": count("unresolved")},
        "bill_treatments": {e.image: e.treatment for e in entries},
        "flagged_bills_in_figures": [e.image for e in entries
                                     if e.treatment in ("output", "input") and e.note != "posted"],
        "on_hold_bills": [e.image for e in entries if e.treatment == "input_on_hold"],
        "pending_bills": [{"image": e.image, "why": e.note} for e in entries if e.treatment == "unresolved"],
        "rate_table": gst_rates.verification(),
        "simplifications": ["all purchase credit treated as eligible unless flagged",
                            "credit is set against tax in the legal order (IGST credit first); unused credit is carried forward",
                            "no interest, late fee or reverse charge"],
        "not_filed": True,
    }


def format_draft(d: dict) -> str:
    row = lambda name, m: f"  {name:<34}{m['cgst']:>12}{m['sgst']:>12}{m['igst']:>12}"
    c = d["bill_counts"]
    lines = [
        f"GSTR-3B-STYLE DRAFT  |  {d['label'].upper()}  |  NOT FILED",
        f"{d['client']}  (GSTIN {d['client_gstin']})   month {d['month']}",
        "",
        f"  {'':<34}{'CGST':>12}{'SGST':>12}{'IGST':>12}",
        f"  3.1 Outward taxable value: {d['outward_taxable_value']}",
        row("3.1 Output tax", d["output_tax"]),
        row("4A  Input credit, eligible", d["itc_eligible"]),
        row("    Input credit ON HOLD", d["itc_on_hold"]),
        row("6.1 Net payable in cash", d["net_payable"]),
        row("    Credit carried forward", d["credit_carried_forward"]),
        row("    Payable if held credit approved", d["net_if_held_credit_approved"]),
        "",
        f"  Bills: {c['sales']} sales, {c['purchases']} purchases counted; {c['credit_on_hold']} with credit on hold; "
        f"{c['duplicates_excluded']} duplicates excluded; {c['pending_not_in_figures']} pending (NOT in the figures).",
    ]
    if d["flagged_bills_in_figures"]:
        lines.append(f"  Flagged but counted at corrected amounts: {', '.join(d['flagged_bills_in_figures'])}")
    if d["on_hold_bills"]:
        lines.append(f"  Credit on hold: {', '.join(d['on_hold_bills'])}")
    for p in d["pending_bills"]:
        lines.append(f"  Pending: {p['image']} ({p['why']})")
    rt = d.get("rate_table") or {}
    if rt.get("verified"):
        lines.append(f"  GST slabs: {rt['status']} (verified {rt['verified_on']} via Olostep; {rt['source']}).")
    if rt.get("warning"):
        lines.append(f"  WARNING: {rt['warning']}")
    lines += ["", "  Simplified model: " + "; ".join(d["simplifications"]) + ".",
              "  The agent prepares; it never files. An accountant must review and approve."]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the GSTR-3B-style draft for a month already run by agent.run.")
    parser.add_argument("--month", required=True, help="YYYY-MM")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.month):
        raise SystemExit("--month must look like 2026-11")
    client = json.loads((ROOT / "data" / "client.json").read_text())
    ledger = Ledger()
    if ledger.counts(args.month) == {"posted": 0, "flagged": 0, "failed": 0}:
        raise SystemExit(f"Nothing in the ledger for {args.month}. Run: python -m agent.run --month {args.month}")
    draft = compute_draft(ledger, args.month, client)
    ledger.close()
    out = ROOT / "drafts" / f"{args.month}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(draft, indent=2) + "\n")
    print(format_draft(draft))
    print(f"\nSaved: {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
