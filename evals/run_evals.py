"""Measure the agent against the ground truth.   python evals/run_evals.py --version v1

Runs the full pipeline on data/bills (extractions come from data/cache when available, so a
rerun costs no API calls), then scores it on the six metrics in SPEC.md:
  1 field-level extraction accuracy      4 false-flag rate (clean bills sent to review)
  2 exact-match GST payable              5 human-review rate
  3 catch rate of planted errors         6 average latency per bill
Results go to evals/results/<version>.json and a comparison table of all versions is printed."""
import argparse
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import gst                                           # noqa: E402
from agent import run as agent_run                              # noqa: E402
from data.generate_bills import utilise_credit                  # noqa: E402
from tools.extract import PROMPT_VERSION, CACHE_DIR, ExtractedBill  # noqa: E402
from tools.ledger import Ledger                                 # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent / "results"
DATA_ERRORS = ("wrong_total", "invalid_gstin", "old_rate", "duplicate")
IMAGE_DEFECTS = ("blurry", "rotated")
EXPECTED_CODE = {"wrong_total": "total_mismatch", "invalid_gstin": "gstin_seller_invalid",
                 "old_rate": "old_rate", "duplicate": "duplicate"}
HEADER_FIELDS = ("invoice_no", "date", "seller_name", "seller_gstin", "buyer_name", "buyer_gstin")
TOTAL_FIELDS = (("taxable_total", "taxable"), ("cgst_total", "cgst"), ("sgst_total", "sgst"),
                ("igst_total", "igst"), ("round_off", "round_off"), ("total", "total"))
LINE_FIELDS = ("item_name", "qty", "rate", "gst_rate", "amount")


# ------------------------------------------------------------ field accuracy ----

def _same(a, b, numeric: bool) -> bool:
    """Numbers are compared as numbers (the truth stores money as text like '9750.00'),
    names and ids as case-insensitive text."""
    if numeric:
        return abs(float(a) - float(b)) < 0.005
    return str(a).strip().lower() == str(b).strip().lower()


def compare_fields(bill, truth: dict) -> tuple:
    """Return (correct, total, names of wrong fields) for one bill against its truth file.
    A bill that could not be read scores 0 correct. Extra lines count as wrong fields."""
    t_lines = truth["lines"]
    total = len(HEADER_FIELDS) + len(TOTAL_FIELDS) + len(LINE_FIELDS) * len(t_lines)
    if bill is None:
        return 0, total, ["(unreadable)"]
    wrong = []
    t_head = {"invoice_no": truth["invoice_no"], "date": truth["date"],
              "seller_name": truth["seller"]["name"], "seller_gstin": truth["seller"]["gstin"],
              "buyer_name": truth["buyer"]["name"], "buyer_gstin": truth["buyer"]["gstin"]}
    for f in HEADER_FIELDS:
        if not _same(getattr(bill, f), t_head[f], numeric=False):
            wrong.append(f)
    for attr, key in TOTAL_FIELDS:
        if not _same(getattr(bill, attr), truth["totals"][key], numeric=True):
            wrong.append(attr)
    t_key = {"item_name": "item_name", "qty": "qty", "rate": "rate", "gst_rate": "gst_rate", "amount": "taxable"}
    for n, tl in enumerate(t_lines):
        line = bill.lines[n] if n < len(bill.lines) else None
        for f in LINE_FIELDS:
            if line is None or not _same(getattr(line, f), tl[t_key[f]], numeric=f != "item_name"):
                wrong.append(f"line.{f}")
    extra = max(0, len(bill.lines) - len(t_lines))
    wrong += ["line.extra"] * (extra * len(LINE_FIELDS))
    return total + extra * len(LINE_FIELDS) - len(wrong), total + extra * len(LINE_FIELDS), wrong


def load_raw(stem: str):
    """The model's raw reading (before repairs), straight from the cache."""
    f = CACHE_DIR / f"{stem}.json"
    return ExtractedBill.model_validate(json.loads(f.read_text())["bill"]) if f.exists() else None


# ------------------------------------------------------------------- scoring ----

def gst_exact_auto_only(db_path: Path, month: str, truths: dict, client: dict, posted_ids: set) -> tuple:
    """Is the GST right for the bills the agent handled WITHOUT a human (the posted ones)?
    The agent's figures from the posted ledger are compared with the truth for exactly those
    bills, so pending and flagged bills (left for a human on purpose) do not count against it."""
    ledger = Ledger(db_path)
    actual = gst.compute_draft(ledger, month, client, include_review=False)
    ledger.close()
    heads = gst.HEADS
    sums = {k: {h: Decimal("0") for h in heads} for k in ("output", "input", "input_on_hold")}
    for bid in posted_ids:
        e = truths[bid]["expected"]
        if e["treatment"] in sums:
            for h in heads:
                sums[e["treatment"]][h] += Decimal(e["correct_tax"][h])
    payable, carry = utilise_credit(sums["output"], sums["input"])       # the truth side's own implementation
    fmt = lambda d: {h: f"{v:.2f}" for h, v in d.items()}
    expected = {"output_tax": fmt(sums["output"]), "itc_eligible": fmt(sums["input"]),
                "itc_on_hold": fmt(sums["input_on_hold"]), "net_payable": fmt(payable),
                "credit_carried_forward": fmt(carry)}
    mismatch = {k: {h: [actual[k][h], expected[k][h]] for h in heads if actual[k][h] != expected[k][h]}
                for k in expected if actual[k] != expected[k]}
    return not mismatch, mismatch


def score(month: str, summary: dict, db_path: Path, truths: dict, manifest: dict, client: dict) -> dict:
    db = sqlite3.connect(db_path)
    review = {img[:-4]: json.loads(codes) for img, codes in
              db.execute("SELECT source_image, reason_codes FROM review_queue WHERE run_month = ?", (month,))}
    posted = {img[:-4] for (img,) in db.execute("SELECT source_image FROM posted_bills WHERE run_month = ?", (month,))}
    failed = {img[:-4] for (img,) in db.execute("SELECT source_image FROM failures WHERE run_month = ?", (month,))}
    db.close()

    outcomes = {p.stem: o for p, o in zip(summary["images"], summary["outcomes"])}
    final = {k: (None if isinstance(o, Exception) else o.bill) for k, o in outcomes.items()}
    per_bill, field_errors, silent = [], Counter(), Counter()
    raw_ok = raw_total = fin_ok = fin_total = 0
    for bid, truth in sorted(truths.items()):
        r_ok, r_tot, _ = compare_fields(load_raw(bid), truth)
        f_ok, f_tot, wrong = compare_fields(final.get(bid), truth)
        raw_ok, raw_total, fin_ok, fin_total = raw_ok + r_ok, raw_total + r_tot, fin_ok + f_ok, fin_total + f_tot
        planted = (truth["planted_error"] or {}).get("type")
        status = "flagged" if bid in review else "posted" if bid in posted else "failed"
        field_errors.update(wrong)
        if status == "posted" and wrong:                  # wrong data went into the ledger unflagged
            silent.update(wrong)
        per_bill.append({"bill_id": bid, "planted": planted, "status": status, "codes": review.get(bid, []),
                         "fields_wrong": wrong, "fields_correct": f_ok, "fields_total": f_tot})
    by_id = {b["bill_id"]: b for b in per_bill}

    # 3. catch rates
    data_bills = [b for b in per_bill if b["planted"] in DATA_ERRORS]
    caught = [b for b in data_bills if b["status"] == "flagged"]
    right_reason = [b for b in caught if EXPECTED_CODE[b["planted"]] in b["codes"]]
    defect_bills = [b for b in per_bill if b["planted"] in IMAGE_DEFECTS]
    defect_flagged = [b for b in defect_bills if b["status"] == "flagged"]
    defect_correct = [b for b in defect_bills if b["status"] != "flagged" and not b["fields_wrong"]]
    missed = [b["bill_id"] + ":" + b["planted"] for b in data_bills if b["status"] != "flagged"]

    # 4. false flags: clean bills (no planted error) that went to review
    clean = [b for b in per_bill if b["planted"] is None]
    false_flags = [b for b in clean if b["status"] == "flagged"]

    # 2. exact GST payable
    ledger = Ledger(db_path)
    draft = gst.compute_draft(ledger, month, client)
    ledger.close()
    expected = manifest["expected_draft"]
    keys = ("output_tax", "itc_eligible", "itc_on_hold", "net_payable", "credit_carried_forward")
    mismatch = {k: {h: [draft[k][h], expected[k][h]] for h in gst.HEADS if draft[k][h] != expected[k][h]}
                for k in keys if draft[k] != expected[k]}
    payable_gap = sum(abs(Decimal(draft["net_payable"][h]) - Decimal(expected["net_payable"][h])) for h in gst.HEADS)

    exact_auto, auto_mismatch = gst_exact_auto_only(db_path, month, truths, client, posted)
    durations = [o.duration_s for o in outcomes.values() if not isinstance(o, Exception)]
    n = len(truths)
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    metrics = {
        "field_accuracy_raw_pct": pct(raw_ok, raw_total),
        "field_accuracy_final_pct": pct(fin_ok, fin_total),
        "bills_fully_correct": sum(1 for b in per_bill if not b["fields_wrong"]),
        "gst_exact_all": not mismatch,
        "gst_exact_auto_only": exact_auto,
        "auto_processed_bills": len(posted),
        "pending_bills": draft["bill_counts"]["pending_not_in_figures"],
        "gst_payable_gap_rupees": f"{payable_gap:.2f}",
        "data_errors_caught": f"{len(caught)}/{len(data_bills)}",
        "data_error_catch_pct": pct(len(caught), len(data_bills)),
        "data_error_right_reason_pct": pct(len(right_reason), len(data_bills)),
        "image_defect_pass": f"{len(defect_flagged) + len(defect_correct)}/{len(defect_bills)}",
        "image_defect_pass_pct": pct(len(defect_flagged) + len(defect_correct), len(defect_bills)),
        "planted_15_pass": f"{len(caught) + len(defect_flagged) + len(defect_correct)}/{len(data_bills) + len(defect_bills)}",
        "false_flag_pct": pct(len(false_flags), len(clean)),
        "false_flags": f"{len(false_flags)}/{len(clean)}",
        "review_rate_pct": pct(len(review), n),
        "failed_bills": len(failed),
        "avg_latency_s": round(sum(durations) / len(durations), 2) if durations else None,
    }
    causes = failure_causes(per_bill, clean, false_flags, missed, defect_bills, caught, right_reason, silent)
    causes += draft_gap_causes(per_bill, truths, draft["bill_treatments"])
    causes.sort(key=lambda c: (-float(c.get("tax_at_stake_rs", 0)), -c["count"]))
    return {"metrics": metrics, "failure_causes": causes,
            "details": {"false_flags": [{"bill": b["bill_id"], "codes": b["codes"], "wrong_fields": b["fields_wrong"]}
                                        for b in false_flags],
                        "missed": missed, "gst_mismatch": mismatch, "gst_mismatch_auto_only": auto_mismatch,
                        "field_errors_final": dict(field_errors.most_common()),
                        "silent_misreads_posted": dict(silent.most_common()),
                        "per_bill": per_bill},
            "draft": draft}


def failure_causes(per_bill, clean, false_flags, missed, defect_bills, caught, right_reason, silent) -> list:
    """Group what went wrong into causes, biggest first."""
    causes = []
    ff = Counter()
    for b in false_flags:
        ff[", ".join(sorted(set(w for w in b["fields_wrong"] if w != "(unreadable)"))) or "no misread (rule too strict?)"] += 1
    for why, n in ff.items():
        causes.append({"cause": f"false flag: clean bill sent to review because of misread [{why}]", "count": n})
    if missed:
        causes.append({"cause": f"planted error not flagged: {', '.join(missed)}", "count": len(missed)})
    wrong_reason = [b for b in caught if b not in right_reason]
    if wrong_reason:
        causes.append({"cause": "flagged for a different reason than the planted error", "count": len(wrong_reason)})
    unflagged_bad_defects = [b for b in defect_bills if b["status"] != "flagged" and b["fields_wrong"]]
    if unflagged_bad_defects:
        causes.append({"cause": "damaged image misread and posted without a flag", "count": len(unflagged_bad_defects)})
    silent_bills = [b for b in per_bill if b["status"] == "posted" and b["fields_wrong"]
                    and b not in unflagged_bad_defects]
    if silent_bills:
        fields = Counter(w for b in silent_bills for w in b["fields_wrong"])
        causes.append({"cause": "posted with a wrong field and no flag: " + ", ".join(f"{f} x{n}" for f, n in fields.most_common(4)),
                       "count": len(silent_bills)})
    return sorted(causes, key=lambda c: -c["count"])


def draft_gap_causes(per_bill: list, truths: dict, actual: dict) -> list:
    """Where the GST draft treats a bill differently from the truth, grouped by cause, with the
    tax at stake. This is what explains a GST payable that is not an exact match."""
    groups = {}
    for b in per_bill:
        truth = truths[b["bill_id"]]
        want, got = truth["expected"]["treatment"], actual.get(b["bill_id"] + ".png", "?")
        if want == got:
            continue
        key = (b["planted"] or "clean", want, got)
        g = groups.setdefault(key, {"bills": [], "fields": Counter(), "tax": Decimal("0")})
        g["bills"].append(b["bill_id"])
        g["fields"].update(w for w in b["fields_wrong"] if w != "(unreadable)")
        g["tax"] += sum((Decimal(v) for v in truth["expected"]["correct_tax"].values()), Decimal("0"))
    out = []
    for (planted, want, got), g in groups.items():
        misread = ", ".join(f"{f} x{n}" for f, n in g["fields"].most_common(3)) or "no misread"
        out.append({"cause": f"GST draft: {planted} bill expected '{want}' but draft has '{got}' "
                             f"[{', '.join(g['bills'])}]; misread fields: {misread}",
                    "count": len(g["bills"]), "tax_at_stake_rs": f"{g['tax']:.2f}"})
    return out


# ------------------------------------------------------------------ output ----

TABLE_COLUMNS = [("version", "version"), ("field_accuracy_raw_pct", "fields raw %"),
                 ("field_accuracy_final_pct", "fields final %"), ("gst_exact_all", "GST exact (all)"),
                 ("gst_exact_auto_only", "GST exact (auto only)"), ("pending_bills", "pending"),
                 ("data_errors_caught", "data errors caught"), ("image_defect_pass", "image defects ok"),
                 ("false_flags", "false flags"), ("review_rate_pct", "review rate %"), ("avg_latency_s", "latency s")]


def print_table() -> None:
    rows = []
    for f in sorted(RESULTS_DIR.glob("v*.json")):
        r = json.loads(f.read_text())
        rows.append({"version": r["version"], **r["metrics"]})
    if not rows:
        return
    widths = [max(len(title), *(len(str(r.get(key, ""))) for r in rows)) for key, title in TABLE_COLUMNS]
    print("\n" + "  ".join(title.ljust(w) for (_, title), w in zip(TABLE_COLUMNS, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(str(r.get(key, "")).ljust(w) for (key, _), w in zip(TABLE_COLUMNS, widths)))


def main() -> None:
    parser = argparse.ArgumentParser(description="Score the agent against the ground truth.")
    parser.add_argument("--version", required=True, help="label for this run, e.g. v1")
    parser.add_argument("--notes", default="", help="what changed since the last version")
    parser.add_argument("--month", default="2026-11")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--no-second-look", action="store_true", help="switch off the sharpened re-read")
    parser.add_argument("--no-second-opinion", action="store_true", help="switch off the main-model re-read")
    args = parser.parse_args()

    truths = {p.stem: json.loads(p.read_text()) for p in sorted((ROOT / "data" / "truth").glob("B*.json"))}
    manifest = json.loads((ROOT / "data" / "truth" / "_manifest.json").read_text())
    client = json.loads((ROOT / "data" / "client.json").read_text())

    db_path = Path(tempfile.mkdtemp()) / "eval.db"          # a throwaway ledger: evals never touch yours
    summary = agent_run.run(args.month, ROOT / "data" / "bills", args.workers, db_path=db_path,
                            use_second_look=not args.no_second_look, use_second_opinion=not args.no_second_opinion)
    if summary["not_processed"]:
        raise SystemExit("Run incomplete (daily quota). Run this command again later; cached bills are reused.")

    result = score(args.month, summary, db_path, truths, manifest, client)
    models = Counter(o.model for o in summary["outcomes"] if not isinstance(o, Exception))
    result.update({"version": args.version, "notes": args.notes,
                   "config": {"models": dict(models), "min_confidence": agent_run.MIN_CONFIDENCE,
                              "prompt_version": PROMPT_VERSION, "bills": len(truths), "month": args.month,
                              "second_look": not args.no_second_look, "second_opinion": not args.no_second_opinion,
                              "second_look_result": summary["second_look"],
                              "second_opinion_result": summary["second_opinion"]}})
    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{args.version}.json"
    out.write_text(json.dumps(result, indent=2, default=str) + "\n")

    m = result["metrics"]
    print(f"\n=== {args.version} ===  models: {dict(models)}")
    for key, value in m.items():
        print(f"  {key:30} {value}")
    print("\nTop failure causes:")
    for c in result["failure_causes"][:5]:
        stake = f"  (tax at stake Rs. {c['tax_at_stake_rs']})" if "tax_at_stake_rs" in c else ""
        print(f"  x{c['count']}  {c['cause']}{stake}")
    if result["details"]["gst_mismatch"]:
        print(f"GST (all bills) differs from expected in: {json.dumps(result['details']['gst_mismatch'])}")
    if result["details"]["gst_mismatch_auto_only"]:
        print(f"GST (auto-processed only) differs in: {json.dumps(result['details']['gst_mismatch_auto_only'])}")
    print(f"\nSaved {out.relative_to(ROOT)}")
    print_table()


if __name__ == "__main__":
    main()
