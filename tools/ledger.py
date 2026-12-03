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

    def reset_month(self, month: str) -> None:
        """Re-running a month starts clean, so the run is repeatable."""
        for table in ("posted_bills", "review_queue", "failures"):
            self.db.execute(f"DELETE FROM {table} WHERE run_month = ?", (month,))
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

    def post_bill(self, bill: ExtractedBill, kind: str, month: str, image: str) -> int:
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
        self.db.commit()
        return cur.lastrowid

    def record_failure(self, month: str, image: str, reason: str) -> None:
        self.db.execute("INSERT INTO failures (run_month, source_image, reason, created_at) VALUES (?,?,?,?)",
                        (month, image, reason, _now()))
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

    def approve_review(self, review_id: int) -> int:
        """The accountant accepts a flagged bill AS PRINTED: it is posted to the ledger and the
        queue entry is marked approved. Raises ValueError (with a message safe to show) if it can't."""
        row = self.db.execute("SELECT run_month, source_image, kind, payload, status FROM review_queue WHERE id = ?",
                              (review_id,)).fetchone()
        if row is None or row[4] != "pending":
            raise ValueError("This item is not waiting for review any more.")
        month, image, kind, payload, _ = row
        if kind not in ("purchase", "sale"):
            raise ValueError("Cannot approve: it is unclear whether this is a purchase or a sale. Reject it, "
                             "or fix the source bill and run the agent again.")
        try:
            bill_id = self.post_bill(ExtractedBill.model_validate_json(payload), kind, month, image)
        except sqlite3.IntegrityError:
            raise ValueError("This invoice is already in the ledger, so approving would double count it. Reject it.")
        self.db.execute("UPDATE review_queue SET status = 'approved' WHERE id = ?", (review_id,))
        self.db.commit()
        return bill_id

    def reject_review(self, review_id: int) -> None:
        """The accountant rejects a flagged bill: it never enters the figures."""
        cur = self.db.execute("UPDATE review_queue SET status = 'rejected' WHERE id = ? AND status = 'pending'",
                              (review_id,))
        self.db.commit()
        if cur.rowcount == 0:
            raise ValueError("This item is not waiting for review any more.")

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
