"""Plain-language owner summary of the GST draft.

Gemini only WORDS the summary; every number comes from the computed draft. A checker then makes
sure the text contains no money figure that is not in the draft. If Gemini is unavailable, or
invents a number, we fall back to a plain template written in Python. The agent prepares and never files."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional

from agent import llm

ROOT = Path(__file__).resolve().parent.parent
HEADS = ("cgst", "sgst", "igst")

SYSTEM_PROMPT = """You write a short summary of a GST draft for a small shop owner who is not an accountant.
Rules: at most 120 words, plain simple English, amounts in rupees (use the Rs. sign).
Use ONLY the numbers in the JSON you are given. Never calculate, add, round or invent any figure.
Say clearly that this is a draft for the accountant to approve and that nothing has been filed.
Explain in simple words what is waiting for the accountant (credit on hold, pending bills)."""


def build_facts(draft: dict) -> dict:
    """The only numbers the model may use. Totals are added up here, in Python, never by the model."""
    total = lambda key: sum(Decimal(draft[key][h]) for h in HEADS)
    return {
        "month": draft["month"], "shop": draft["client"],
        "total_sales_before_tax_rs": draft["outward_taxable_value"],
        "tax_collected_on_sales_rs": f"{total('output_tax'):.2f}",
        "tax_credit_from_purchases_rs": f"{total('itc_eligible'):.2f}",
        "tax_to_pay_in_cash_rs": f"{total('net_payable'):.2f}",
        "credit_on_hold_for_review_rs": f"{total('itc_on_hold'):.2f}",
        "tax_to_pay_if_held_credit_approved_rs": f"{total('net_if_held_credit_approved'):.2f}",
        "unused_credit_carried_forward_rs": f"{total('credit_carried_forward'):.2f}",
        "bills": draft["bill_counts"],
        "bills_waiting_for_accountant": len(draft["on_hold_bills"]) + len(draft["pending_bills"]),
    }


def template_summary(draft: dict) -> str:
    """Plain Python fallback: always correct, never fancy."""
    f = build_facts(draft)
    text = (f"Draft GST summary for {f['shop']}, {f['month']}. Sales before tax: Rs. {f['total_sales_before_tax_rs']}. "
            f"Tax collected on sales: Rs. {f['tax_collected_on_sales_rs']}. Tax credit from purchases: "
            f"Rs. {f['tax_credit_from_purchases_rs']}. Tax to pay in cash: Rs. {f['tax_to_pay_in_cash_rs']}.")
    if Decimal(f["credit_on_hold_for_review_rs"]) > 0:
        text += (f" Rs. {f['credit_on_hold_for_review_rs']} of credit is on hold until the accountant reviews it; "
                 f"if approved, tax to pay becomes Rs. {f['tax_to_pay_if_held_credit_approved_rs']}.")
    if f["bills_waiting_for_accountant"]:
        text += f" {f['bills_waiting_for_accountant']} bills are waiting for the accountant."
    return text + " This is a draft for the accountant to approve. Nothing has been filed."


def _numbers(text: str) -> list:
    """Money-like numbers in a text: ones with a decimal point or at least 3 digits."""
    found = []
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        clean = raw.replace(",", "").rstrip(".")
        if "." in clean or len(clean) >= 3:
            try:
                found.append(Decimal(clean))
            except InvalidOperation:
                pass
    return found


def invented_numbers(text: str, facts: dict) -> list:
    """Numbers in `text` that do not appear in `facts` (compared at 2 decimals). Years are fine."""
    allowed = {Decimal("2026")}
    for n in _numbers(json.dumps(facts)):
        allowed.add(n)
    allowed |= {a.quantize(Decimal("0.01")) for a in allowed}
    return [n for n in _numbers(text) if n not in allowed and n.quantize(Decimal("0.01")) not in allowed]


def owner_summary(draft: dict, generate: Callable = llm.generate, cache_dir: Optional[Path] = None) -> dict:
    """Return {'text', 'source': 'gemini'|'template', 'model', 'note'}. Cached per draft, so the same
    numbers never cost a second API call."""
    facts = build_facts(draft)
    key = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:16]
    cache_file = (cache_dir or ROOT / "drafts") / f"summary_{draft['month']}.json"
    if cache_file.exists():
        saved = json.loads(cache_file.read_text())
        if saved.get("facts_key") == key:
            return {**saved["summary"], "note": "cached for these exact numbers"}
    try:
        result = generate("Facts (JSON):\n" + json.dumps(facts, indent=2), system=SYSTEM_PROMPT, temperature=0.2)
        text, bad = result.text.strip(), invented_numbers(result.text, facts)
        if bad:
            summary = {"text": template_summary(draft), "source": "template", "model": "",
                       "note": f"Gemini's text contained numbers not in the draft ({', '.join(map(str, bad))}); "
                               "showing the plain version instead."}
        elif not text:
            raise llm.LLMError("empty answer")
        else:
            summary = {"text": text, "source": "gemini", "model": result.model, "note": "numbers checked against the draft"}
    except llm.LLMError as e:
        summary = {"text": template_summary(draft), "source": "template", "model": "", "note": f"AI unavailable: {e}"}
    if summary["source"] == "gemini":
        cache_file.parent.mkdir(exist_ok=True)
        cache_file.write_text(json.dumps({"facts_key": key, "summary": summary}, indent=2) + "\n")
    return summary
