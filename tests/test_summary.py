"""The owner summary may only use numbers from the computed draft."""
from types import SimpleNamespace

from agent import llm, summary

DRAFT = {
    "month": "2026-11", "client": "Test Shop", "outward_taxable_value": "100000.00",
    "output_tax": {"cgst": "4000.00", "sgst": "4000.00", "igst": "0.00"},
    "itc_eligible": {"cgst": "1000.00", "sgst": "1000.00", "igst": "500.00"},
    "itc_on_hold": {"cgst": "100.00", "sgst": "100.00", "igst": "0.00"},
    "net_payable": {"cgst": "2500.00", "sgst": "3000.00", "igst": "0.00"},
    "credit_carried_forward": {"cgst": "0.00", "sgst": "0.00", "igst": "0.00"},
    "net_if_held_credit_approved": {"cgst": "2400.00", "sgst": "2900.00", "igst": "0.00"},
    "bill_counts": {"sales": 20, "purchases": 30}, "on_hold_bills": ["B003.png"], "pending_bills": [],
}


def fake_generate(text):
    return lambda *a, **k: SimpleNamespace(text=text, model="fake-model")


def test_facts_are_summed_in_python():
    f = summary.build_facts(DRAFT)
    assert f["tax_to_pay_in_cash_rs"] == "5500.00" and f["credit_on_hold_for_review_rs"] == "200.00"
    assert f["tax_collected_on_sales_rs"] == "8000.00" and f["bills_waiting_for_accountant"] == 1


def test_a_faithful_summary_is_accepted(tmp_path):
    ok = "Draft only, nothing filed. You collected Rs. 8,000.00 tax and would pay Rs. 5500.00 in cash. 20 sales."
    result = summary.owner_summary(DRAFT, fake_generate(ok), tmp_path)
    assert result["source"] == "gemini" and result["text"] == ok


def test_an_invented_number_is_rejected_and_replaced_by_the_template(tmp_path):
    bad = "You will pay Rs. 6200.00 in cash. This is a draft."
    result = summary.owner_summary(DRAFT, fake_generate(bad), tmp_path)
    assert result["source"] == "template" and "6200" in result["note"] and "6200" not in result["text"]
    assert "5500.00" in result["text"] and "Nothing has been filed" in result["text"]


def test_ai_unavailable_falls_back_to_the_template(tmp_path):
    def down(*a, **k):
        raise llm.LLMError("busy")
    result = summary.owner_summary(DRAFT, down, tmp_path)
    assert result["source"] == "template" and "AI unavailable" in result["note"]


def test_same_numbers_are_not_sent_to_the_model_twice(tmp_path):
    calls = []
    def counting(*a, **k):
        calls.append(1)
        return SimpleNamespace(text="Draft, nothing filed. Pay Rs. 5500.00.", model="m")
    summary.owner_summary(DRAFT, counting, tmp_path)
    again = summary.owner_summary(DRAFT, counting, tmp_path)
    assert len(calls) == 1 and "cached" in again["note"]
