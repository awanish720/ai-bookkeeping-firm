"""SQLite ledger: posted bills, the human review queue, and failures.

Money is stored as TEXT holding an exact decimal ("1234.50"), never a float, so sums are
exact. A unique index on (seller GSTIN, invoice no) makes double-posting impossible even if
a bug in the agent let a duplicate through."""
import json
import os
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional

from tools.extract import ExtractedBill
from tools.validate import D, Issue

DEFAULT_DB = Path(__file__).resolve().parent.parent / "ledger.db"   # *.db is gitignored

SCHEMA = """
CREATE TABLE IF NOT EXISTS posted_bills (
    id INTEGER PRIMARY KEY,
    run_month TEXT NOT NULL, source_image TEXT NOT NULL, kind TEXT NOT NULL,
    invoice_no TEXT NOT NULL, bill_date TEXT NOT NULL,
    seller_name TEXT, seller_gstin TEXT NOT NULL, buyer_name TEXT, buyer_gstin TEXT,
    taxable TEXT, cgst TEXT, sgst TEXT, igst TEXT, round_off TEXT, total TEXT,
    confidence REAL, created_at TEXT NOT NULL,
    UNIQUE (seller_gstin, invoice_no)
);
CREATE TABLE IF NOT EXISTS posted_lines (
    bill_id INTEGER NOT NULL REFERENCES posted_bills(id) ON DELETE CASCADE,
    item_name TEXT, qty TEXT, rate TEXT, gst_rate INTEGER, amount TEXT
);
CREATE TABLE IF NOT EXISTS review_queue (
    id INTEGER PRIMARY KEY,
    run_month TEXT NOT NULL, source_image TEXT NOT NULL, kind TEXT,
    seller_gstin TEXT, invoice_no TEXT,
    reason_codes TEXT NOT NULL, reasons TEXT NOT NULL,   -- JSON lists
    confidence REAL, payload TEXT NOT NULL,              -- the extracted bill as JSON
    status TEXT NOT NULL DEFAULT 'pending',              -- pending / approved / rejected
    created_at TEXT NOT NULL
);
-- Append-only: every change of state (posted, queued, approved, rejected, failed, deleted by --force) is a row.
-- Nothing in the code updates or deletes these rows, and reset_month() leaves them alone.
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL, run_month TEXT NOT NULL, source_image TEXT NOT NULL,
    action TEXT NOT NULL,                                -- posted / queued / approved / rejected / failed / deleted_by_force
    from_status TEXT, to_status TEXT,
    actor TEXT NOT NULL,                                 -- agent / reviewer / force-rerun
    detail TEXT                                          -- JSON: reasons, ids, anything useful
);
-- A reviewer's correction before approving: the original reading is in review_queue.payload, the corrected bill
-- (what was posted) is here, with a field-by-field list of changes. Both versions are always kept.
CREATE TABLE IF NOT EXISTS review_edits (
    id INTEGER PRIMARY KEY,
    review_id INTEGER NOT NULL, run_month TEXT NOT NULL, source_image TEXT NOT NULL,
    posted_bill_id INTEGER, ts TEXT NOT NULL, actor TEXT NOT NULL,
    original TEXT NOT NULL, corrected TEXT NOT NULL,     -- the bill as JSON, before and after
    changes TEXT NOT NULL, remaining_issues TEXT NOT NULL  -- JSON lists
);
CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY,
    run_month TEXT NOT NULL, source_image TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _money(x: float) -> str:
    return f"{D(x):.2f}"


class Ledger:
    def __init__(self, path=None):
        path = path or os.getenv("LEDGER_DB") or DEFAULT_DB
        self.db = sqlite3.connect(str(path))
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---- audit log ----

    def audit(self, month: str, image: str, action: str, from_status, to_status, actor: str, detail=None) -> None:
        """Append one row to the audit log. Callers commit together with the change they describe."""
        self.db.execute(
            "INSERT INTO audit_log (ts, run_month, source_image, action, from_status, to_status, actor, detail) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (_now(), month, image, action, from_status, to_status, actor,
             json.dumps(detail, default=str) if detail is not None else None))

    def audit_entries(self, month: str, image: Optional[str] = None) -> list:
        sql, args = "SELECT id, ts, source_image, action, from_status, to_status, actor, detail FROM audit_log " \
                    "WHERE run_month = ?", [month]
        if image:
            sql, args = sql + " AND source_image = ?", args + [image]
        keys = ("id", "ts", "image", "action", "from_status", "to_status", "actor", "detail")
        return [dict(zip(keys, r)) | {"detail": json.loads(r[7]) if r[7] else None}
                for r in self.db.execute(sql + " ORDER BY id", args)]

    def reset_month(self, month: str, actor: str = "force-rerun") -> None:
        """Start the month from nothing (only `agent.run --force` calls this). Every row it removes is first
        written to the audit log, so even a forced rerun leaves a record of what was thrown away."""
        for image, status in self.db.execute(
                "SELECT source_image, status FROM review_queue WHERE run_month = ?", (month,)).fetchall():
            self.audit(month, image, "deleted_by_force", f"review:{status}", None, actor)
        for (image,) in self.db.execute("SELECT source_image FROM posted_bills WHERE run_month = ?", (month,)).fetchall():
            self.audit(month, image, "deleted_by_force", "posted", None, actor)
        for table in ("posted_bills", "review_queue", "failures", "review_edits"):    # the audit log keeps the edits
            self.db.execute(f"DELETE FROM {table} WHERE run_month = ?", (month,))
        self.db.commit()

    def processed_images(self, month: str) -> set:
        """Images that already have a final outcome and must not be redone by a normal rerun: posted to the
        ledger, or decided (approved / rejected) by a human. Pending and failed bills are NOT in this set."""
        posted = self.db.execute("SELECT source_image FROM posted_bills WHERE run_month = ?", (month,))
        decided = self.db.execute("SELECT source_image FROM review_queue WHERE run_month = ? AND status != 'pending'",
                                  (month,))
        return {r[0] for r in posted} | {r[0] for r in decided}

    def clear_unfinished(self, month: str, images: list) -> None:
        """Before re-evaluating these images: drop their still-pending queue entries and old failures (a human
        has not decided on them, so nothing is overwritten). Recorded in the audit log."""
        for image in images:
            cur = self.db.execute("DELETE FROM review_queue WHERE run_month = ? AND source_image = ? AND status = 'pending'",
                                  (month, image))
            if cur.rowcount:
                self.audit(month, image, "requeue_replaced", "review:pending", None, "agent")
            self.db.execute("DELETE FROM failures WHERE run_month = ? AND source_image = ?", (month, image))
        self.db.commit()

    def is_duplicate(self, seller_gstin: str, invoice_no: str) -> bool:
        """Has this seller's invoice number already been posted OR queued for review?"""
        args = (seller_gstin, invoice_no)
        posted = self.db.execute(
            "SELECT 1 FROM posted_bills WHERE seller_gstin = ? AND invoice_no = ?", args).fetchone()
        queued = self.db.execute(
            "SELECT 1 FROM review_queue WHERE seller_gstin = ? AND invoice_no = ? AND status != 'rejected'",
            args).fetchone()
        return bool(posted or queued)

    def post_bill(self, bill: ExtractedBill, kind: str, month: str, image: str, actor: str = "agent",
                  detail: Optional[dict] = None) -> int:
        cur = self.db.execute(
            "INSERT INTO posted_bills (run_month, source_image, kind, invoice_no, bill_date, seller_name, "
            "seller_gstin, buyer_name, buyer_gstin, taxable, cgst, sgst, igst, round_off, total, confidence, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (month, image, kind, bill.invoice_no.strip(), bill.date, bill.seller_name,
             bill.seller_gstin.strip().upper(), bill.buyer_name, bill.buyer_gstin.strip().upper(),
             _money(bill.taxable_total), _money(bill.cgst_total), _money(bill.sgst_total),
             _money(bill.igst_total), _money(bill.round_off), _money(bill.total), bill.confidence, _now()))
        bill_id = cur.lastrowid
        self.db.executemany(
            "INSERT INTO posted_lines VALUES (?,?,?,?,?,?)",
            [(bill_id, l.item_name, str(l.qty), _money(l.rate), l.gst_rate, _money(l.amount)) for l in bill.lines])
        self.audit(month, image, "posted", None, "posted", actor,
                   {"posted_bill_id": bill_id, "kind": kind, "invoice_no": bill.invoice_no.strip(), **(detail or {})})
        self.db.commit()
        return bill_id

    def queue_for_review(self, bill: ExtractedBill, kind: Optional[str], month: str, image: str,
                         issues: list) -> int:
        cur = self.db.execute(
            "INSERT INTO review_queue (run_month, source_image, kind, seller_gstin, invoice_no, reason_codes, "
            "reasons, confidence, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (month, image, kind, bill.seller_gstin.strip().upper(), bill.invoice_no.strip(),
             json.dumps([i.code for i in issues]), json.dumps([i.message for i in issues]),
             bill.confidence, bill.model_dump_json(), _now()))
        self.audit(month, image, "queued", None, "review:pending", "agent",
                   {"review_id": cur.lastrowid, "codes": [i.code for i in issues]})
        self.db.commit()
        return cur.lastrowid

    def record_failure(self, month: str, image: str, reason: str) -> None:
        self.db.execute("INSERT INTO failures (run_month, source_image, reason, created_at) VALUES (?,?,?,?)",
                        (month, image, reason, _now()))
        self.audit(month, image, "failed", None, "failed", "agent", {"reason": reason})
        self.db.commit()

    def counts(self, month: str) -> dict:
        one = lambda sql: self.db.execute(sql, (month,)).fetchone()[0]
        return {"posted": one("SELECT COUNT(*) FROM posted_bills WHERE run_month = ?"),
                "flagged": one("SELECT COUNT(*) FROM review_queue WHERE run_month = ?"),
                "failed": one("SELECT COUNT(*) FROM failures WHERE run_month = ?")}

    def posted_total(self, month: str, kind: str) -> Decimal:
        """Exact sum of grand totals for one kind (used in tests and the run summary)."""
        rows = self.db.execute("SELECT total FROM posted_bills WHERE run_month = ? AND kind = ?", (month, kind))
        return sum((Decimal(r[0]) for r in rows), Decimal("0"))

    def posted_bills(self, month: str) -> list:
        """Posted bills with their lines as [(amount, slab)], for the GST engine."""
        out = []
        rows = self.db.execute("SELECT id, source_image, kind, invoice_no, seller_gstin, buyer_gstin "
                               "FROM posted_bills WHERE run_month = ? ORDER BY source_image", (month,)).fetchall()
        for bill_id, image, kind, invoice_no, seller, buyer in rows:
            lines = [(Decimal(a), int(g)) for a, g in self.db.execute(
                "SELECT amount, gst_rate FROM posted_lines WHERE bill_id = ?", (bill_id,))]
            out.append({"image": image, "kind": kind, "invoice_no": invoice_no,
                        "seller_gstin": seller, "buyer_gstin": buyer, "lines": lines})
        return out

    def review_items(self, month: str) -> list:
        """Review-queue entries (pending only) with reasons and the extracted bill JSON."""
        rows = self.db.execute("SELECT id, source_image, kind, reason_codes, reasons, payload FROM review_queue "
                               "WHERE run_month = ? AND status = 'pending' ORDER BY source_image", (month,))
        return [{"id": i, "image": img, "kind": kind, "codes": json.loads(codes),
                 "reasons": json.loads(reasons), "payload": payload} for i, img, kind, codes, reasons, payload in rows]

    # ---- human decisions on the review queue (used by the UI) ----

    def approve_review(self, review_id: int, actor: str = "reviewer", correction: Optional[dict] = None) -> int:
        """The accountant accepts a flagged bill AS PRINTED: it is posted to the ledger and the
        queue entry is marked approved. Raises ValueError (with a message safe to show) if it can't."""
        row = self.db.execute("SELECT run_month, source_image, kind, payload, status FROM review_queue WHERE id = ?",
                              (review_id,)).fetchone()
        if row is None or row[4] != "pending":
            raise ValueError("This item is not waiting for review any more.")
        month, image, kind, payload, _ = row
        bill = ExtractedBill.model_validate_json(payload)
        if correction:                       # from tools.correct.apply_corrections: the corrected, recalculated bill
            bill, kind = correction["bill"], correction["kind"]
        if kind not in ("purchase", "sale"):
            raise ValueError("Cannot approve: it is unclear whether this is a purchase or a sale. Reject it, "
                             "or fix the source bill and run the agent again.")
        try:
            bill_id = self.post_bill(bill, kind, month, image, actor, {"review_id": review_id})
        except sqlite3.IntegrityError:
            self.db.rollback()
            raise ValueError("This invoice is already in the ledger, so approving would double count it. Reject it.")
        self.db.execute("UPDATE review_queue SET status = 'approved' WHERE id = ?", (review_id,))
        detail = {"review_id": review_id, "posted_bill_id": bill_id}
        if correction:
            remaining = [{"code": i.code, "message": i.message} for i in correction["remaining_issues"]]
            self.db.execute(
                "INSERT INTO review_edits (review_id, run_month, source_image, posted_bill_id, ts, actor, original, "
                "corrected, changes, remaining_issues) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (review_id, month, image, bill_id, _now(), actor, payload, bill.model_dump_json(),
                 json.dumps(correction["changes"]), json.dumps(remaining)))
            detail.update(changes=correction["changes"], remaining_issues=remaining)
        self.audit(month, image, "approved_with_edits" if correction else "approved", "review:pending",
                   "review:approved", actor, detail)
        self.db.commit()
        return bill_id

    def reject_review(self, review_id: int, actor: str = "reviewer") -> None:
        """The accountant rejects a flagged bill: it never enters the figures."""
        row = self.db.execute("SELECT run_month, source_image FROM review_queue WHERE id = ? AND status = 'pending'",
                              (review_id,)).fetchone()
        if row is None:
            raise ValueError("This item is not waiting for review any more.")
        self.db.execute("UPDATE review_queue SET status = 'rejected' WHERE id = ?", (review_id,))
        self.audit(row[0], row[1], "rejected", "review:pending", "review:rejected", actor, {"review_id": review_id})
        self.db.commit()

    def edits(self, month: str) -> list:
        """Corrections made before approval: original and corrected bill side by side, plus what changed."""
        rows = self.db.execute("SELECT review_id, source_image, posted_bill_id, ts, actor, original, corrected, changes, "
                               "remaining_issues FROM review_edits WHERE run_month = ? ORDER BY id", (month,))
        return [{"review_id": r, "image": img, "posted_bill_id": pb, "ts": ts, "actor": actor,
                 "original": json.loads(o), "corrected": json.loads(c), "changes": json.loads(ch),
                 "remaining_issues": json.loads(ri)} for r, img, pb, ts, actor, o, c, ch, ri in rows]

    def decided_reviews(self, month: str) -> list:
        rows = self.db.execute("SELECT id, source_image, status, reason_codes FROM review_queue "
                               "WHERE run_month = ? AND status != 'pending' ORDER BY id", (month,))
        return [{"id": i, "image": img, "status": st, "codes": json.loads(codes)} for i, img, st, codes in rows]

    def posted_summary(self, month: str) -> list:
        """One row per posted bill, for lists (the API and UI). Money as text, exactly as stored."""
        rows = self.db.execute(
            "SELECT id, source_image, kind, invoice_no, bill_date, seller_name, seller_gstin, buyer_name, "
            "buyer_gstin, total FROM posted_bills WHERE run_month = ? ORDER BY source_image", (month,))
        keys = ("id", "image", "kind", "invoice_no", "date", "seller_name", "seller_gstin",
                "buyer_name", "buyer_gstin", "total")
        return [dict(zip(keys, r)) for r in rows]
