"""Run the agent on one month of bills:  python -m agent.run --month 2026-11

For each bill image:  extract (Gemini vision) -> validate (plain Python) -> post to the ledger,
or send to the human review queue with the reasons. Every step is logged as a JSON line in
traces/<month>.jsonl so the UI can replay the agent's reasoning.

The agent prepares; it never files, sends or pays anything."""
import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from agent import llm
from tools import gst_rates
from tools.extract import ExtractError, extract_bill_cached
from tools.ledger import Ledger
from tools.normalize import normalize_bill
from tools.validate import Issue, validate_bill

ROOT = Path(__file__).resolve().parent.parent
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "0.80"))   # below this, a human looks


class Trace:
    """Append-only JSON-lines log. A lock keeps lines whole when several threads write."""
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.lock = path, threading.Lock()
        path.write_text("")                       # one trace file per run, overwritten

    def log(self, image: str, step: str, tool: str, inp: str, out: str, started: float, model: str = ""):
        event = {"ts": datetime.now().isoformat(timespec="milliseconds"), "image": image, "step": step,
                 "tool": tool, "input": inp, "output": out,
                 "duration_ms": round((time.time() - started) * 1000), "model": model}
        with self.lock, self.path.open("a") as f:
            f.write(json.dumps(event) + "\n")


# Problems that usually mean "the model misread the picture", as opposed to "the bill itself is wrong".
READING_CODES = {"gstin_seller_invalid", "gstin_seller_missing", "gstin_buyer_invalid", "not_client_bill",
                 "date_unreadable", "date_out_of_month"}


def reading_problems(bill, client: dict, month: str) -> set:
    """Reading-type issues a bill would have, judged on a repaired copy (no ledger needed)."""
    copy = bill.model_copy(deep=True)
    normalize_bill(copy, client["gstin"])
    return {i.code for i in validate_bill(copy, client, month).issues} & READING_CODES


def second_look(path: Path, outcome, client: dict, month: str, trace: Trace, stop: threading.Event,
                cache_only: bool = False):
    """If a bill has reading-type problems, read it again from a sharpened, enlarged copy and keep
    the new reading ONLY if it has strictly fewer reading problems. A bill that is genuinely wrong
    (e.g. a printed GSTIN with a bad checksum) reads the same again, so it is not 'fixed' and still
    goes to review. Returns (outcome, tried, improved)."""
    if isinstance(outcome, Exception) or stop.is_set():
        return outcome, False, False
    before = reading_problems(outcome.bill, client, month)
    if not before:
        return outcome, False, False
    started = time.time()
    try:
        retry = extract_bill_cached(path, enhanced=True, cache_only=cache_only)
    except llm.QuotaExhausted:
        stop.set()
        return outcome, True, False
    except (ExtractError, llm.LLMError):
        trace.log(path.name, "second_look", "extract_bill(enhanced)", ", ".join(sorted(before)),
                  "retry failed; keeping the first reading", started)
        return outcome, True, False
    after = reading_problems(retry.bill, client, month)
    improved = len(after) < len(before)
    trace.log(path.name, "second_look", "extract_bill(enhanced)", "sharpened 2x copy; problems before: " + ", ".join(sorted(before)),
              f"problems after: {', '.join(sorted(after)) or 'none'} -> " + ("kept the new reading" if improved else "kept the first reading"),
              started, retry.model + (" (cache)" if retry.from_cache else ""))
    return (retry if improved else outcome), True, improved


def is_low_confidence(bill) -> bool:
    return bill.confidence < MIN_CONFIDENCE or bool(bill.unclear_fields)


def failed_checks(bill, client: dict, month: str) -> set:
    """Codes of the validator checks this reading fails, judged on a repaired copy (no ledger, so a duplicate
    can't show up here: a duplicate is about the ledger, not about how well the picture was read)."""
    copy = bill.model_copy(deep=True)
    normalize_bill(copy, client["gstin"])
    return {i.code for i in validate_bill(copy, client, month).issues}


def opinion_reasons(bill, client: dict = None, month: str = None) -> list:
    """Why this reading deserves a second opinion from the main model (empty list = it does not).

    Two kinds of trigger. (1) The reader says it is unsure: confidence under MIN_CONFIDENCE, or unclear fields.
    (2) The plain-Python checks fail. Version 1 used only (1), and it NEVER fired: the reader reported 95%+
    confidence on every bill, including the two blurry ones it misread (B009 read as year 2024 with a wrong
    GSTIN; B046). Self-reported confidence does not predict misreads; failed checks do. A check can fail because
    the bill itself is wrong, not because it was misread, and the main model will then read the same thing
    again: that costs one extra read and changes nothing."""
    reasons = []
    if bill.confidence < MIN_CONFIDENCE:
        reasons.append(f"confidence {bill.confidence:.2f} is below {MIN_CONFIDENCE}")
    if bill.unclear_fields:
        reasons.append("reader could not read: " + ", ".join(bill.unclear_fields))
    if client is not None and month is not None:
        failed = failed_checks(bill, client, month)
        if failed:
            reasons.append("checks failed: " + ", ".join(sorted(failed)))
    return reasons


def second_opinion(path: Path, outcome, trace: Trace, stop: threading.Event, client: dict = None, month: str = None,
                   cache_only: bool = False):
    """For a doubtful bill (see opinion_reasons), ask the MAIN model once (only if it is healthy) and keep the
    better reading: fewer failed checks wins; if equal, the higher confidence wins; a tie keeps the original.
    Returns (outcome, tried, kept_new, unavailable). If the main model is unhealthy nothing is faked: the original
    stands and the bill goes to review as before. Every decision is written to the trace, with the reason."""
    if isinstance(outcome, Exception) or stop.is_set():
        return outcome, False, False, False
    reasons = opinion_reasons(outcome.bill, client, month)
    if not reasons:
        return outcome, False, False, False
    why = "; ".join(reasons)
    before = outcome.bill.confidence
    started = time.time()
    try:
        opinion = extract_bill_cached(path, main_only=True, cache_only=cache_only)
    except llm.MainModelUnavailable:
        trace.log(path.name, "second_opinion", "extract_bill(main model)", why,
                  "main model not healthy right now: no second opinion, keeping the first reading", started)
        return outcome, False, False, True
    except llm.QuotaExhausted:
        stop.set()
        return outcome, True, False, False
    except ExtractError as e:
        trace.log(path.name, "second_opinion", "extract_bill(main model)", why,
                  f"second opinion failed ({e}); keeping the first reading", started)
        return outcome, True, False, False
    except llm.LLMError as e:                  # no key, no internet, busy service: it could not be asked at all
        trace.log(path.name, "second_opinion", "extract_bill(main model)", why,
                  f"no second opinion ({e}); keeping the first reading", started)
        return outcome, False, False, True
    if client is not None and month is not None:
        n_old, n_new = len(failed_checks(outcome.bill, client, month)), len(failed_checks(opinion.bill, client, month))
    else:
        n_old = n_new = 0
    kept_new = n_new < n_old or (n_new == n_old and opinion.bill.confidence > before)
    trace.log(path.name, "second_opinion", "extract_bill(main model)", why,
              f"main model: {n_new} failed check(s) vs {n_old}, confidence {opinion.bill.confidence:.2f} vs {before:.2f} -> "
              + ("kept the new reading" if kept_new else "kept the first reading"),
              started, opinion.model + (" (cache)" if opinion.from_cache else ""))
    return (opinion if kept_new else outcome), True, kept_new, False


class NotProcessed(Exception):
    """The run stopped (daily quota) before this bill was read. Not a failure: resume later."""


def extract_one(path: Path, trace: Trace, stop: threading.Event, cache_only: bool = False):
    """Worker: read one bill (from the cache if possible). Returns the ExtractionResult, or
    the exception (never raises). After a daily-quota error the other workers stop quickly."""
    started = time.time()
    if stop.is_set():
        return NotProcessed("daily AI quota reached before this bill was read")
    try:
        result = extract_bill_cached(path, cache_only=cache_only)
    except llm.QuotaExhausted as e:
        stop.set()
        trace.log(path.name, "extract", "extract_bill", "image", f"STOPPED: {e}", started)
        return NotProcessed(str(e))
    except (ExtractError, llm.LLMError) as e:
        trace.log(path.name, "extract", "extract_bill", "image", f"FAILED: {e}", started)
        return e
    except Exception as e:                      # one bad bill must never crash the whole run
        err = ExtractError(f"Unexpected problem reading {path.name} ({type(e).__name__}).")
        trace.log(path.name, "extract", "extract_bill", "image", f"FAILED: {type(e).__name__}: {e}", started)
        return err
    b = result.bill
    trace.log(path.name, "extract", "extract_bill", "image",
              f"invoice {b.invoice_no}, {len(b.lines)} lines, total {b.total}, confidence {b.confidence}",
              started, result.model + (" (cache)" if result.from_cache else ""))
    return result


def process_one(path: Path, outcome, client: dict, month: str, ledger: Ledger, trace: Trace) -> dict:
    """Decide the fate of one bill: failed / flagged / posted. Runs in bill order."""
    name = path.name
    if isinstance(outcome, NotProcessed):
        return {"status": "not_processed"}
    if isinstance(outcome, Exception):
        ledger.record_failure(month, name, str(outcome))
        return {"status": "failed", "reason": str(outcome)}

    bill = outcome.bill
    started = time.time()
    notes = normalize_bill(bill, client["gstin"])      # safe repairs of misread GSTINs
    if notes:
        trace.log(name, "normalize", "normalize_bill", "GSTINs", " | ".join(notes), started)
        started = time.time()
    validation = validate_bill(bill, client, month, ledger.is_duplicate)
    issues = list(validation.issues)
    if bill.confidence < MIN_CONFIDENCE:
        issues.append(Issue("low_confidence", f"Extraction confidence {bill.confidence:.2f} is below {MIN_CONFIDENCE}."))
    if bill.unclear_fields:
        issues.append(Issue("unclear_fields", f"The model could not read: {', '.join(bill.unclear_fields)}."))
    trace.log(name, "validate", "validate_bill", f"invoice {bill.invoice_no}",
              "OK" if not issues else "; ".join(i.code for i in issues), started)

    started = time.time()
    if issues:
        review_id = ledger.queue_for_review(bill, validation.kind, month, name, issues)
        trace.log(name, "review", "queue_for_review", f"{len(issues)} issue(s)",
                  f"queued #{review_id}: " + " | ".join(i.message for i in issues), started)
        return {"status": "flagged", "codes": [i.code for i in issues]}
    bill_id = ledger.post_bill(bill, validation.kind, month, name)
    trace.log(name, "ledger", "post_bill", f"{validation.kind} {bill.invoice_no}", f"posted #{bill_id}", started)
    return {"status": "posted"}


def run(month: str, bills_dir: Path, workers: int, limit: int = 0, db_path=None,
        use_second_look: bool = True, use_second_opinion: bool = True, cache_only: bool = False,
        trace_dir: Path = None, force: bool = False) -> dict:
    client = json.loads((ROOT / "data" / "client.json").read_text())
    images = sorted(p for p in bills_dir.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg"))
    if limit:
        images = images[:limit]
    if not images:
        raise SystemExit(f"No bill images found in {bills_dir}. Run: python data/generate_bills.py")

    trace = Trace((trace_dir or ROOT / "traces") / f"{month}.jsonl")
    rates = gst_rates.verification()
    trace.log("(all bills)", "rates", "rate table (verified via Olostep)", "data/gst_rates.json",
              (f"{rates['status']}, verified {rates['verified_on']} against {rates['source']}" if rates["verified"]
               else rates["status"]) + (f". WARNING: {rates['warning']}" if rates.get("warning") else ""), time.time())
    ledger = Ledger(db_path)
    skipped = []
    if force:
        # Explicit opt-in: throw the month away and start again. What is removed is written to the audit log first.
        ledger.reset_month(month)
        trace.log("(all bills)", "rerun", "reset_month", "--force", "cleared posted bills, review queue and failures "
                  "for the month (recorded in the audit log)", time.time())
    else:
        # Safe rerun: a bill that is already posted, approved or rejected is final. Skip it, so a human's decision
        # (or the ledger entry it created) is never overwritten. Pending and failed bills are redone.
        done = ledger.processed_images(month)
        skipped = [p for p in images if p.name in done]
        images = [p for p in images if p.name not in done]
        ledger.clear_unfinished(month, [p.name for p in images])
        for p in skipped:
            trace.log(p.name, "rerun", "skip_processed", "already posted, approved or rejected",
                      "skipped: not read again, not changed (use --force to redo it)", time.time())
        if skipped:
            print(f"Skipping {len(skipped)} bills that are already posted, approved or rejected (use --force to redo them).")
    print(f"Processing {len(images)} bills for {month} for {client['name']} ({workers} readers in parallel)...")
    run_started = time.time()

    # Stage 1: reading is slow network I/O, so do it in parallel. Answers are cached on disk.
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(lambda p: extract_one(p, trace, stop, cache_only), images))

    # A busy service fails some reads. Give those one more try, slowly, after a pause.
    retry = [i for i, o in enumerate(outcomes) if isinstance(o, llm.LLMError) and not isinstance(o, NotProcessed)]
    if retry and not stop.is_set():
        print(f"{len(retry)} bills hit a busy AI service; retrying them once, one at a time...")
        time.sleep(15)
        for i in retry:
            outcomes[i] = extract_one(images[i], trace, stop, cache_only)

    # A second look at bills the model seems to have misread (blur, small print, a dropped digit).
    tried = improved = 0
    if use_second_look:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            looked = list(pool.map(lambda a: second_look(a[0], a[1], client, month, trace, stop, cache_only),
                                       zip(images, outcomes)))
        outcomes = [o for o, _, _ in looked]
        tried, improved = sum(t for _, t, _ in looked), sum(i for _, _, i in looked)

    # A second opinion from the main model, for bills the reader is unsure about OR that fail the plain-Python checks.
    op_tried = op_kept = op_unavailable = 0
    if use_second_opinion:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            opinions = list(pool.map(lambda a: second_opinion(a[0], a[1], trace, stop, client, month, cache_only), zip(images, outcomes)))
        outcomes = [o for o, _, _, _ in opinions]
        op_tried, op_kept = sum(t for _, t, _, _ in opinions), sum(k for _, _, k, _ in opinions)
        op_unavailable = sum(u for _, _, _, u in opinions)

    # Stage 2: decide in bill order, so a duplicate is always seen AFTER its original.
    results = [process_one(p, o, client, month, ledger, trace) for p, o in zip(images, outcomes)]

    counts = ledger.counts(month)
    reasons = Counter(code for r in results for code in r.get("codes", []))
    models = Counter(o.model for o in outcomes if not isinstance(o, Exception))
    failures = Counter(str(o) for o in outcomes if isinstance(o, Exception) and not isinstance(o, NotProcessed))
    not_processed = sum(isinstance(o, NotProcessed) for o in outcomes)
    cached = sum(1 for o in outcomes if not isinstance(o, Exception) and o.from_cache)
    ledger.close()

    print(f"\nposted: {counts['posted']}   flagged: {counts['flagged']}   failed: {counts['failed']}"
          f"   (of {len(images)} bills)")
    if reasons:
        print("flag reasons: " + ", ".join(f"{c} x{n}" for c, n in reasons.most_common()))
    for reason, n in failures.most_common(3):
        print(f"failed x{n}: {reason}")
    if tried:
        print(f"second look (sharpened re-read): tried {tried} bills, improved {improved}")
    if op_tried or op_unavailable:
        print(f"second opinion (main model): tried {op_tried}, kept the new reading {op_kept}, "
              f"main model unavailable for {op_unavailable}")
    if models:
        print("models used: " + ", ".join(f"{m} x{n}" for m, n in models.items()))
    shown = trace.path.relative_to(ROOT) if trace.path.is_relative_to(ROOT) else trace.path
    print(f"time: {time.time() - run_started:.0f}s   read from cache: {cached}   trace: {shown}")
    if not_processed:
        print(f"STOPPED EARLY: the daily AI quota is used up. {not_processed} bills were not read yet; "
              f"everything read so far is cached. Run the same command later to resume.")
    print("Nothing was filed. Flagged bills wait in the review queue for a human.")
    return {"counts": counts, "reasons": dict(reasons), "results": results, "images": images,
            "outcomes": outcomes, "not_processed": not_processed, "skipped": [p.name for p in skipped],
            "second_look": {"tried": tried, "improved": improved},
            "second_opinion": {"tried": op_tried, "kept": op_kept, "main_unavailable": op_unavailable}}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the bookkeeping agent on a month of bills.")
    parser.add_argument("--month", required=True, help="YYYY-MM, e.g. 2026-11")
    parser.add_argument("--bills-dir", type=Path, default=ROOT / "data" / "bills")
    parser.add_argument("--workers", type=int, default=2, help="bills read in parallel")
    parser.add_argument("--limit", type=int, default=0, help="only the first N bills (for quick tests)")
    parser.add_argument("--force", action="store_true",
                        help="redo EVERY bill, discarding posted bills and approve/reject decisions for the month "
                             "(they are written to the audit log first). Without it, processed bills are skipped.")
    parser.add_argument("--no-second-look", action="store_true", help="skip the sharpened re-read of misread bills")
    parser.add_argument("--no-second-opinion", action="store_true", help="skip the main-model re-read of low-confidence bills")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.month):
        raise SystemExit("--month must look like 2026-11")
    summary = run(args.month, args.bills_dir, args.workers, args.limit,
                  use_second_look=not args.no_second_look, use_second_opinion=not args.no_second_opinion, force=args.force)
    if summary["not_processed"]:
        sys.exit(2)          # partial run: lets scripts tell "stopped early" from "finished"


if __name__ == "__main__":
    main()
