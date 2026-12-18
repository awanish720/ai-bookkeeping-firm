"""Smoke test of the Streamlit app with Streamlit's own test harness (no browser, no network)."""
from streamlit.testing.v1 import AppTest

from agent import summary
from tests.test_gst import replay_truth_into
from tests.test_validate import MONTH, ROOT
from tools.ledger import Ledger

APP = str(ROOT / "app" / "streamlit_app.py")


def open_app(tmp_path, monkeypatch):
    db = tmp_path / "ui.db"
    monkeypatch.setenv("LEDGER_DB", str(db))
    led = Ledger(db)
    replay_truth_into(led)
    led.close()
    return AppTest.from_file(APP, default_timeout=60).run(), db


def test_all_six_tabs_render_and_the_draft_is_labelled(tmp_path, monkeypatch):
    at, _ = open_app(tmp_path, monkeypatch)
    assert not at.exception
    assert [t.label for t in at.tabs] == ["Draft", "Review queue", "Agent trace", "Owner summary", "Evals",
                                          "Check a bill"]
    assert any("Draft for accountant approval" in w.value for w in at.warning)
    assert any(m.label == "Credit ON HOLD" for m in at.metric)


def test_approving_a_queue_item_posts_it_and_the_draft_recalculates(tmp_path, monkeypatch):
    at, db = open_app(tmp_path, monkeypatch)
    led = Ledger(db)
    target = next(i for i in led.review_items(MONTH) if "total_mismatch" in i["codes"])
    posted_before = led.counts(MONTH)["posted"]
    led.close()
    cash = lambda a: next(m.value for m in a.metric if m.label == "Tax to pay in cash")
    before = cash(at)
    next(b for b in at.button if b.key == f"approve_{target['id']}").click()
    at.run()
    assert not at.exception
    led = Ledger(db)
    assert led.counts(MONTH)["posted"] == posted_before + 1
    assert target["id"] not in [i["id"] for i in led.review_items(MONTH)]
    led.close()
    assert cash(at) == before          # a wrong-total bill is already counted at its correct amounts


def test_rejecting_removes_the_item_from_the_queue(tmp_path, monkeypatch):
    at, db = open_app(tmp_path, monkeypatch)
    led = Ledger(db)
    target = led.review_items(MONTH)[0]
    led.close()
    next(b for b in at.button if b.key == f"reject_{target['id']}").click()
    at.run()
    led = Ledger(db)
    assert target["id"] not in [i["id"] for i in led.review_items(MONTH)]
    assert led.decided_reviews(MONTH)[0]["status"] == "rejected"
    led.close()


def test_owner_summary_button_shows_the_checked_text(tmp_path, monkeypatch):
    monkeypatch.setattr(summary, "owner_summary",
                        lambda draft, cache_dir=None: {"text": "Draft only. Nothing filed.", "source": "gemini",
                                       "model": "fake", "note": "numbers checked against the draft"})
    at, _ = open_app(tmp_path, monkeypatch)
    next(b for b in at.button if b.label == "Write the owner summary").click()
    at.run()
    assert not at.exception and any("Nothing filed" in i.value for i in at.info)


def test_correct_then_approve_in_the_review_queue(tmp_path, monkeypatch):
    at, db = open_app(tmp_path, monkeypatch)
    led = Ledger(db)
    target = next(i for i in led.review_items(MONTH) if i["image"] == "B003.png")      # seller GSTIN fails the checksum
    held_before = len([1 for r in led.posted_bills(MONTH)])
    led.close()
    next(c for c in at.checkbox if c.key == f"editing_{target['id']}").check()
    at.run()
    assert not at.exception
    next(t for t in at.text_input if t.key == f"seller_gstin_{target['id']}").set_value("33NQZHM8469P9ZC")
    next(b for b in at.button if b.label == "Approve with corrections").click()
    at.run()
    assert not at.exception, at.exception
    led = Ledger(db)
    assert len(led.posted_bills(MONTH)) == held_before + 1
    assert target["id"] not in [i["id"] for i in led.review_items(MONTH)]
    [edit] = led.edits(MONTH)
    assert edit["original"]["seller_gstin"] == "33NQZHM8469P9ZT" and edit["corrected"]["seller_gstin"] == "33NQZHM8469P9ZC"
    assert led.audit_entries(MONTH, "B003.png")[-1]["action"] == "approved_with_edits"
    led.close()
    assert any("approved with" in s.value for s in at.success)
