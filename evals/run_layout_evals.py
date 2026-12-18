"""Score the agent on three bill layouts, side by side.   python evals/run_layout_evals.py --version layouts-v1

The same 20 bills (same ground truth in data/truth/) printed three ways: our original receipt (data/bills),
a thermal till receipt and an A4 tax invoice (data/layouts, made by data/generate_layouts.py). Each layout is run
through the whole pipeline into a throwaway ledger. Readings come from data/cache when present, so a rerun costs no
API calls. Results go to evals/results/<version>.json (the name must not start with 'v': the UI's version table
reads only v*.json, which are full 60-bill runs)."""
import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import run as agent_run                                           # noqa: E402
from data.generate_layouts import LAYOUTS, OUT, pick_subset                  # noqa: E402
from data.generate_bills import make_planted_bills                           # noqa: E402
from evals.run_evals import DATA_ERRORS, EXPECTED_CODE, compare_fields       # noqa: E402
from tools.extract import CACHE_DIR, PROMPT_VERSION, ExtractedBill           # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent / "results"
MONTH = "2026-11"


def bills_dir_for(layout: str, ids: list, scratch: Path) -> tuple:
    """(folder, filename prefix) holding this layout's images for the subset."""
    if layout == "receipt":                                    # the original images, copied so only the subset is read
        folder = scratch / "receipt"
        folder.mkdir()
        source = ROOT / "data" / "bills"
        if not (source / f"{ids[0]}.png").exists():
            source = ROOT / "demo" / "bills"                   # byte-identical bundled copies
        for i in ids:
            shutil.copy(source / f"{i}.png", folder / f"{i}.png")
        return folder, ""
    return OUT / layout, LAYOUTS[layout][0]


def raw_reading(stem: str):
    f = CACHE_DIR / f"{stem}.json"
    return ExtractedBill.model_validate(json.loads(f.read_text())["bill"]) if f.exists() else None


def score_layout(layout: str, ids: list, truths: dict, workers: int, scratch: Path, **flags) -> dict:
    folder, prefix = bills_dir_for(layout, ids, scratch)
    db = scratch / f"{layout}.db"
    summary = agent_run.run(MONTH, folder, workers, db_path=db, trace_dir=scratch / f"trace-{layout}", **flags)
    if summary["not_processed"]:
        raise SystemExit("Run incomplete (daily quota). Run this command again later; cached readings are reused.")
    con = sqlite3.connect(db)
    flagged = {img: json.loads(c) for img, c in con.execute("SELECT source_image, reason_codes FROM review_queue")}
    posted = {r[0] for r in con.execute("SELECT source_image FROM posted_bills")}
    con.close()
    outcomes = {p.stem: o for p, o in zip(summary["images"], summary["outcomes"])}
    per_bill, raw_ok = [], [0, 0, 0, 0]
    for bid in ids:
        stem = prefix + bid
        img = next(p.name for p in summary["images"] if p.stem == stem)
        o = outcomes[stem]
        r_ok, r_tot, _ = compare_fields(raw_reading(stem), truths[bid])
        f_ok, f_tot, wrong = compare_fields(None if isinstance(o, Exception) else o.bill, truths[bid])
        raw_ok[0] += r_ok; raw_ok[1] += r_tot; raw_ok[2] += f_ok; raw_ok[3] += f_tot
        planted = (truths[bid]["planted_error"] or {}).get("type")
        per_bill.append({"bill_id": bid, "image": img, "planted": planted, "fields_wrong": wrong,
                         "status": "flagged" if img in flagged else "posted" if img in posted else "failed",
                         "codes": flagged.get(img, []), "duration_s": None if isinstance(o, Exception) else o.duration_s})
    data = [b for b in per_bill if b["planted"] in DATA_ERRORS]
    caught = [b for b in data if b["status"] == "flagged"]
    right = [b for b in caught if EXPECTED_CODE[b["planted"]] in b["codes"]]
    clean = [b for b in per_bill if b["planted"] is None]
    false_flags = [b for b in clean if b["status"] == "flagged"]
    silent = [b for b in per_bill if b["status"] == "posted" and b["fields_wrong"]]     # wrong data posted, no flag
    times = [b["duration_s"] for b in per_bill if b["duration_s"]]
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return {"layout": layout, "bills": len(ids),
            "metrics": {"fields_raw_pct": pct(raw_ok[0], raw_ok[1]), "fields_final_pct": pct(raw_ok[2], raw_ok[3]),
                        "bills_fully_correct": f"{sum(1 for b in per_bill if not b['fields_wrong'])}/{len(ids)}",
                        "data_errors_caught": f"{len(caught)}/{len(data)}", "right_reason": f"{len(right)}/{len(data)}",
                        "false_flags": f"{len(false_flags)}/{len(clean)}", "review_rate_pct": pct(len(flagged), len(ids)),
                        "silent_misreads_posted": len(silent), "failed": sum(b["status"] == "failed" for b in per_bill),
                        "avg_read_s": round(sum(times) / len(times), 2) if times else None},
            "second_look": summary["second_look"], "second_opinion": summary["second_opinion"],
            "models": dict(Counter(o.model for o in outcomes.values() if not isinstance(o, Exception))),
            "silent_misreads": [{"bill": b["bill_id"], "wrong": b["fields_wrong"]} for b in silent],
            "false_flag_detail": [{"bill": b["bill_id"], "codes": b["codes"], "wrong": b["fields_wrong"]} for b in false_flags],
            "per_bill": per_bill}


def main() -> None:
    ap = argparse.ArgumentParser(description="Score the agent per bill layout.")
    ap.add_argument("--version", required=True, help="label, e.g. layouts-v1 (must not start with 'v')")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--no-second-opinion", action="store_true")
    args = ap.parse_args()
    if args.version.startswith("v"):
        raise SystemExit("Use a name that does not start with 'v' (those files are the 60-bill version table).")

    ids = [b.bill_id for b in pick_subset(make_planted_bills())]
    truths = {i: json.loads((ROOT / "data" / "truth" / f"{i}.json").read_text()) for i in ids}
    scratch = Path(tempfile.mkdtemp())
    results = [score_layout(layout, ids, truths, args.workers, scratch, use_second_opinion=not args.no_second_opinion)
               for layout in ("receipt", *LAYOUTS)]
    out = {"version": args.version, "month": MONTH, "bills_per_layout": len(ids), "bill_ids": ids,
           "prompt_version": PROMPT_VERSION, "layouts": results}
    RESULTS_DIR.mkdir(exist_ok=True)
    (RESULTS_DIR / f"{args.version}.json").write_text(json.dumps(out, indent=2, default=str) + "\n")

    keys = list(results[0]["metrics"])
    print(f"\n=== {args.version}: {len(ids)} bills per layout ===")
    print(f"{'':26}" + "".join(f"{r['layout']:>12}" for r in results))
    for k in keys:
        print(f"{k:26}" + "".join(f"{str(r['metrics'][k]):>12}" for r in results))
    for r in results:
        for d in r["silent_misreads"]:
            print(f"  {r['layout']}: {d['bill']} posted with wrong fields {d['wrong']}")
        for d in r["false_flag_detail"]:
            print(f"  {r['layout']}: false flag {d['bill']} {d['codes']} (wrong fields: {d['wrong']})")
    print(f"\nSaved evals/results/{args.version}.json")


if __name__ == "__main__":
    main()
