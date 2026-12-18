"""The 150-item rate table: every new item is backed by a chart row, and unknown items are never guessed."""
import json
import re

from tools import add_rate_items, gst_rates
from tools.verify_rates import verify
from tests.test_validate import ROOT

TABLE = json.loads((ROOT / "data" / "gst_rates.json").read_text())

CHART = """
1 I 1006 Rice, other than pre-packaged and labelled Nil 22.09.2025
2 I 1006 Rice, pre-packaged and labelled 5% 22.09.2025
3 I 3304 Talcum powder, Face powder 5% 22.09.2025
4 I 3304 Beauty or make-up preparations and preparations for the care of the skin 18% 22.09.2025
"""


def test_the_table_has_about_150_items_and_every_slab_is_a_current_one():
    items = TABLE["items"]
    assert 145 <= len(items) <= 155
    assert {v["slab"] for v in items.values()} <= set(TABLE["current_slabs"])
    assert all(re.fullmatch(r"\d{4}", v["hsn"]) for v in items.values())
    assert len({k.lower() for k in items}) == len(items)               # no two spellings of one name


def test_every_added_item_records_the_chart_row_it_was_checked_against():
    original = {"Ponni Rice", "Toor Dal"}                              # the first 28 predate `basis`
    added = [k for k, v in TABLE["items"].items() if "basis" in v]
    assert len(added) >= 120 and not original & set(added)
    assert all(TABLE["items"][k]["basis"].startswith(TABLE["items"][k]["hsn"]) or TABLE["items"][k]["hsn"] in TABLE["items"][k]["basis"] for k in added)


def test_lookup_finds_the_new_items_and_nothing_else():
    assert gst_rates.lookup_slab("basmati rice 5kg") == 5 and gst_rates.lookup_slab("Cement 50kg") == 18
    assert gst_rates.lookup_slab("Fresh Fish") == 0 and gst_rates.lookup_slab("Pan Masala 50g") == 40
    assert gst_rates.lookup_slab("Quantum Widget") is None            # unknown stays unknown


def test_the_builder_adds_only_items_a_chart_row_supports():
    from tools.verify_rates import parse_chart
    rows = parse_chart(CHART)
    table = {"items": {}}
    cands = [("Basmati Rice 5kg", "1006", 5, "pre-packaged"),      # supported
             ("Loose Rice", "1006", 5, "other than"),              # the 'other than pre-packaged' row is Nil, not 5%
             ("Face Cream 50g", "3304", 18, "Beauty"),             # supported
             ("Talcum 18pc", "3304", 18, "Talcum"),                # the Talcum row is 5%, not 18%
             ("Mystery", "9999", 5, "x")]                          # no such heading
    added, problems = add_rate_items.build(rows, table, cands)
    assert set(added) == {"Basmati Rice 5kg", "Face Cream 50g"} and len(problems) == 3
    assert added["Basmati Rice 5kg"]["basis"].startswith("1006 Rice, pre-packaged")


def test_the_verifier_accepts_the_whole_table_shape():
    report = verify({"items": {"Basmati Rice 5kg": {"slab": 5, "hsn": "1006"}, "Wrong": {"slab": 18, "hsn": "1006"}}}, CHART)
    assert [r["status"] for r in report["results"]] == ["ok", "mismatch"]


def test_regenerating_the_bills_keeps_the_extra_items(tmp_path, monkeypatch):
    from data import generate_bills as gb
    monkeypatch.setattr(gb, "__file__", str(tmp_path / "generate_bills.py"))
    (tmp_path / "gst_rates.json").write_text(json.dumps({"items": {"Cement 50kg": {"slab": 18, "hsn": "2523"}}}))
    gb.write_rate_table()
    items = json.loads((tmp_path / "gst_rates.json").read_text())["items"]
    assert "Cement 50kg" in items and "Ponni Rice" in items
