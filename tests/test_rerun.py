"""Safe reruns: a rerun never overwrites a bill a human approved or rejected, and every state change is audited.

The reader is faked with the ground truth (no network, no key); the whole run() pipeline is real."""
import json

import pytest

from agent import run as agent_run
from tests.test_validate import MONTH, TRUTH, truth_to_bill
from tools.extract import ExtractionResult
from tools.ledger import Ledger

TRUTH_BY_IMAGE = {json.loads(p.read_text())["image"]: json.loads(p.read_text()) for p in TRUTH}


@pytest.fixture
def env(tmp_path, monkeypatch):
    bills = tmp_path / "bills"
    bills.mkdir()
    for name in TRUTH_BY_IMAGE:
        (bills / name).write_bytes(b"not a real image; the reader is faked")
    reads = []

    def fake(path, cache_dir=None, enhanced=False, main_only=False, cache_only=False):
        reads.append(path.name)
        return ExtractionResult(truth_to_bill(TRUTH_BY_IMAGE[path.name]), "fake", 0.0)
    monkeypatch.setattr(agent_run, "extract_bill_cached", fake)
    return {"bills": bills, "db": tmp_path / "rerun.db", "traces": tmp_path / "traces", "reads": reads}


def go(env, **kw):
    return agent_run.run(MONTH, env["bills"], workers=1, db_path=env["db"], trace_dir=env["traces"],
                         use_second_look=False, use_second_opinion=False, **kw)


def queue_row(ledger, code):
    rows = ledger.db.execute("SELECT id, source_image FROM review_queue WHERE reason_codes LIKE ? AND status = 'pending'",
                             (f'%"{code}"%',)).fetchall()
    return rows[0]


def test_approve_then_rerun_keeps_it_approved(env):
    go(env)
    led = Ledger(env["db"])
    review_id, image = queue_row(led, "total_mismatch")
    led.approve_review(review_id)
    status = lambda: led.db.execute("SELECT status FROM review_queue WHERE id = ?", (review_id,)).fetchone()[0]
    posted_row = lambda: led.db.execute("SELECT id, created_at, total FROM posted_bills WHERE source_image = ?",
                                        (image,)).fetchall()
    assert status() == "approved"
    before_row = posted_row()
    led.close()

    env["reads"].clear()
    summary = go(env)                                   # a normal rerun, no --force

    led = Ledger(env["db"])
    assert status() == "approved"                       # still approved
    assert posted_row() == before_row                   # same ledger row, untouched
    assert image in summary["skipped"] and image not in env["reads"]      # not even read again
    led.close()


def test_a_rejected_bill_stays_rejected_and_is_not_requeued(env):
    go(env)
    led = Ledger(env["db"])
    review_id, image = queue_row(led, "old_rate")
    led.reject_review(review_id)
    led.close()
    go(env)
    led = Ledger(env["db"])
    rows = led.db.execute("SELECT status FROM review_queue WHERE source_image = ?", (image,)).fetchall()
    assert rows == [("rejected",)]                      # one row, still rejected, no new pending copy
    led.close()


def test_a_rerun_changes_nothing_when_nothing_is_new(env):
    go(env)
    led = Ledger(env["db"])
    before = led.counts(MONTH), len(led.review_items(MONTH))
    led.close()
    go(env)
    led = Ledger(env["db"])
    assert (led.counts(MONTH), len(led.review_items(MONTH))) == before      # no doubles, nothing lost
    led.close()


def test_a_rerun_picks_up_a_bill_that_failed_before(env, monkeypatch):
    real = agent_run.extract_bill_cached
    name = sorted(TRUTH_BY_IMAGE)[0]

    def flaky(path, **kw):
        if path.name == name:
            from tools.extract import ExtractError
            raise ExtractError("blurry")
        return real(path, **kw)
    monkeypatch.setattr(agent_run, "extract_bill_cached", flaky)
    go(env)
    led = Ledger(env["db"])
    assert led.counts(MONTH)["failed"] == 1
    led.close()
    monkeypatch.setattr(agent_run, "extract_bill_cached", real)
    go(env)
    led = Ledger(env["db"])
    assert led.counts(MONTH)["failed"] == 0
    handled = led.db.execute("SELECT (SELECT COUNT(*) FROM posted_bills WHERE source_image = ?) + "
                             "(SELECT COUNT(*) FROM review_queue WHERE source_image = ?)", (name, name)).fetchone()[0]
    assert handled == 1                                  # now posted or queued, exactly once
    led.close()


def test_force_redoes_everything_and_audits_what_it_discarded(env):
    go(env)
    led = Ledger(env["db"])
    review_id, image = queue_row(led, "total_mismatch")
    led.approve_review(review_id)
    led.close()
    env["reads"].clear()
    summary = go(env, force=True)
    assert summary["skipped"] == [] and len(env["reads"]) == len(TRUTH_BY_IMAGE)      # everything read again
    led = Ledger(env["db"])
    # the human's decision is gone (that is what --force means) ...
    assert led.db.execute("SELECT status FROM review_queue WHERE source_image = ?", (image,)).fetchone()[0] == "pending"
    # ... but the audit log still remembers the approval and records the deletion
    actions = [(e["action"], e["actor"]) for e in led.audit_entries(MONTH, image)]
    assert ("approved", "reviewer") in actions and ("deleted_by_force", "force-rerun") in actions
    led.close()


def test_every_state_change_is_in_the_audit_log(env):
    go(env)
    led = Ledger(env["db"])
    counts = led.counts(MONTH)
    entries = led.audit_entries(MONTH)
    assert sum(e["action"] == "posted" for e in entries) == counts["posted"]
    assert sum(e["action"] == "queued" for e in entries) == counts["flagged"]
    review_id, image = queue_row(led, "gstin_seller_invalid")
    led.approve_review(review_id)
    other_id, other = queue_row(led, "old_rate")
    led.reject_review(other_id)
    mine = lambda img: [(e["action"], e["from_status"], e["to_status"], e["actor"]) for e in led.audit_entries(MONTH, img)]
    assert mine(image) == [("queued", None, "review:pending", "agent"),
                           ("posted", None, "posted", "reviewer"),
                           ("approved", "review:pending", "review:approved", "reviewer")]
    assert mine(other)[-1] == ("rejected", "review:pending", "review:rejected", "reviewer")
    first = led.audit_entries(MONTH)[0]
    assert first["ts"] and first["detail"] is not None
    led.close()


def test_the_audit_log_survives_a_month_reset(env):
    go(env)
    led = Ledger(env["db"])
    n = len(led.audit_entries(MONTH))
    led.reset_month(MONTH)
    assert len(led.audit_entries(MONTH)) > n          # old rows kept, deletions added
    led.close()
