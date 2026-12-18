"""The draft must say where its GST slabs were verified, and warn when that check is old or failed."""
import json
from datetime import date

from agent import gst
from tests.test_gst import replay_truth_into
from tests.test_validate import CLIENT, MONTH
from tools import gst_rates
from tools.ledger import Ledger


def record(tmp_path, fetched="2026-12-05T10:38:20", mismatches=(), not_found=(), checked=None):
    checked = checked if checked is not None else len(gst_rates.load_rates()["items"])
    f = tmp_path / "rate_sources.json"
    f.write_text(json.dumps({"source_url": "https://x.gov.in/c.pdf", "source_description": "official chart",
                             "fetched_at": fetched, "items_ok": checked, "items_checked": checked,
                             "mismatches": list(mismatches), "not_found": list(not_found)}))
    return f


def test_a_fresh_clean_check_is_reported_without_a_warning(tmp_path):
    v = gst_rates.verification(record(tmp_path), today=date(2026, 12, 6))
    assert v["verified"] and v["all_match"] and not v["stale"] and "warning" not in v
    n = len(gst_rates.load_rates()["items"])
    assert v["status"] == f"{n}/{n} slabs match the official chart" and v["via"] == "Olostep"


def test_items_added_after_the_last_olostep_check_are_called_out(tmp_path):
    v = gst_rates.verification(record(tmp_path, checked=28), today=date(2026, 12, 6))
    n = len(gst_rates.load_rates()["items"])
    assert v["items_not_yet_checked_via_olostep"] == n - 28 and "added after the last Olostep check" in v["warning"]


def test_an_old_check_warns(tmp_path):
    v = gst_rates.verification(record(tmp_path), today=date(2027, 2, 1))
    assert v["stale"] and "more than 30 days" in v["warning"]


def test_a_check_with_mismatches_warns(tmp_path):
    v = gst_rates.verification(record(tmp_path, mismatches=[{"item": "x"}]), today=date(2026, 12, 6))
    assert not v["all_match"] and "did not match" in v["warning"]


def test_no_check_at_all_warns(tmp_path):
    v = gst_rates.verification(tmp_path / "missing.json")
    assert not v["verified"] and "verify_rates" in v["warning"]


def test_the_real_draft_carries_the_committed_provenance(tmp_path):
    led = Ledger(tmp_path / "p.db")
    replay_truth_into(led)
    d = gst.compute_draft(led, MONTH, CLIENT)
    led.close()
    assert d["rate_table"]["verified"] and d["rate_table"]["via"] == "Olostep"
    assert "Olostep" in gst.format_draft(d)
