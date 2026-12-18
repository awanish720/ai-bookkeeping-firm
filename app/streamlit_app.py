"""Review UI for the AI bookkeeping firm.   streamlit run app/streamlit_app.py

Six tabs: Draft (GSTR-3B-style, held credit, pending bills), Review queue (approve/reject with
the draft recalculated), Agent trace (live step log), Owner summary (Gemini words the computed
numbers), Evals (version comparison), Check a bill (read one image, nothing is posted).
DEMO_MODE=1 (the Hugging Face Space): the ledger is rebuilt from the bundled synthetic bills and the
committed cache, never calling the AI, and every visitor gets a private copy. The agent prepares; it never files."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import check, gst, llm, summary   # noqa: E402
from app import demo                          # noqa: E402
from tools import correct                     # noqa: E402
from tools.extract import ExtractedBill, ExtractError   # noqa: E402
from tools.ledger import Ledger               # noqa: E402

HEADS = ("cgst", "sgst", "igst")
DEMO = os.getenv("DEMO_MODE") == "1"
MAX_CHECKS, MAX_UPLOAD_BYTES = 5, 5 * 1024 * 1024        # per session; one image at most 5 MB
RESULTS_DIR = ROOT / "evals" / "results"
TRACE_DIR = demo.DEMO_TRACE_DIR if DEMO else ROOT / "traces"          # demo mode never writes inside the project
DRAFTS_DIR = demo.DEMO_DRAFTS_DIR if DEMO else None                   # None = the project's default folder
BILLS_DIR = demo.DEMO_BILLS if DEMO else ROOT / "data" / "bills"

st.set_page_config(page_title="AI Bookkeeping Firm", layout="wide")
client = json.loads((ROOT / "data" / "client.json").read_text())


def total(d: dict) -> Decimal:
    return sum((Decimal(d[h]) for h in HEADS), Decimal("0"))


def head_row(label: str, d: dict) -> dict:
    return {"": label, "CGST": d["cgst"], "SGST": d["sgst"], "IGST": d["igst"], "Total": f"{total(d):.2f}"}


# ---------------------------------------------------------------- sidebar ----

@st.cache_resource(show_spinner="Building the demo ledger from the synthetic bills...")
def demo_seed_path() -> str:
    """Once per process: the seed ledger rebuilt from the bundled bills and the cache (no AI calls).
    The container builds it at start (python -m app.demo); this builds it if it is somehow missing."""
    return str(demo.ensure_seed())


@st.cache_resource
def ai_limiter() -> demo.UsageLimiter:
    """One cap on AI calls per hour across ALL visitors, to protect the shared API key."""
    return demo.UsageLimiter(int(os.getenv("MAX_AI_CALLS_PER_HOUR", "40")))


st.title("AI Bookkeeping Firm")
st.caption(f"{client['name']}  |  GSTIN {client['gstin']}  |  the agent prepares, a human approves, nothing is filed")
if DEMO:
    st.info("Demo with synthetic bills. Resets on restart.")
    seed = Path(demo_seed_path())
    if "ledger_path" not in st.session_state:                  # every visitor gets a private ledger
        st.session_state["ledger_path"] = str(demo.new_session_ledger(seed))
    ledger_path = st.session_state["ledger_path"]
else:
    ledger_path = None
month = st.sidebar.text_input("Month (YYYY-MM)", value="2026-11", disabled=DEMO)
ledger = Ledger(ledger_path)
counts = ledger.counts(month)
st.sidebar.metric("Posted bills", counts["posted"])
st.sidebar.metric("In review queue", len(ledger.review_items(month)))
st.sidebar.metric("Failed to read", counts["failed"])

running = False
if DEMO:
    if st.sidebar.button("Reset my demo"):
        demo.reset_session_ledger(Path(ledger_path), seed)
        st.session_state["flash"] = ("ok", "Demo reset: all review decisions undone.")
        st.rerun()
    st.sidebar.caption("Your approvals and rejections are private to this browser session.")
else:
    proc = st.session_state.get("agent_proc")
    running = proc is not None and proc.poll() is None
    if st.sidebar.button("Run the agent on this month", disabled=running):
        log = open(ROOT / "traces" / "ui_run.log", "w") if (ROOT / "traces").exists() else None
        st.session_state["agent_proc"] = subprocess.Popen(
            [sys.executable, "-m", "agent.run", "--month", month], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        st.rerun()
    if running:
        st.sidebar.info("Agent is running. Watch the Agent trace tab.")
    st.sidebar.caption("Re-running re-reads the bills (cached answers are reused) and clears review decisions "
                       "for the month.")

flash = st.session_state.pop("flash", None)
if flash:
    (st.success if flash[0] == "ok" else st.error)(flash[1])

if counts == {"posted": 0, "flagged": 0, "failed": 0}:
    st.info(f"Nothing in the ledger for {month} yet. Use 'Run the agent on this month' in the sidebar, "
            f"or run:  python -m agent.run --month {month}")

draft = gst.compute_draft(ledger, month, client)
tab_draft, tab_review, tab_trace, tab_summary, tab_evals, tab_check = st.tabs(
    ["Draft", "Review queue", "Agent trace", "Owner summary", "Evals", "Check a bill"])

# ------------------------------------------------------------------ draft ----

with tab_draft:
    st.warning(f"**{draft['label']}**. GSTR-3B-style figures, NOT FILED. An accountant must review and approve.")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Tax to pay in cash", f"Rs. {total(draft['net_payable']):,.2f}")
    c2.metric("Tax on sales", f"Rs. {total(draft['output_tax']):,.2f}")
    c3.metric("Credit from purchases", f"Rs. {total(draft['itc_eligible']):,.2f}")
    c4.metric("Credit ON HOLD", f"Rs. {total(draft['itc_on_hold']):,.2f}")
    st.subheader(f"{draft['month']}: outward taxable value Rs. {Decimal(draft['outward_taxable_value']):,.2f}")
    st.dataframe(pd.DataFrame([
        head_row("3.1 Output tax on sales", draft["output_tax"]),
        head_row("4A  Input credit, eligible", draft["itc_eligible"]),
        head_row("    Input credit ON HOLD (not used above)", draft["itc_on_hold"]),
        head_row("6.1 Tax payable in cash", draft["net_payable"]),
        head_row("    Credit carried forward", draft["credit_carried_forward"]),
        head_row("    Cash payable if the held credit is approved", draft["net_if_held_credit_approved"]),
    ]), hide_index=True)
    with st.expander("How the credit was set against the tax (legal order: IGST credit first)"):
        st.dataframe(pd.DataFrame([{"Credit": c.upper(), **{t.upper(): draft["itc_utilised"][c][t] for t in HEADS}}
                                   for c in HEADS]), hide_index=True)
    b = draft["bill_counts"]
    st.write(f"**Bills:** {b['sales']} sales and {b['purchases']} purchases counted; {b['credit_on_hold']} with "
             f"credit on hold; {b['duplicates_excluded']} duplicates excluded; "
             f"**{b['pending_not_in_figures']} pending and NOT in the figures**.")
    if draft["on_hold_bills"]:
        st.write("**Credit on hold:** " + ", ".join(draft["on_hold_bills"]))
    if draft["flagged_bills_in_figures"]:
        st.write("**Flagged but counted at corrected amounts:** " + ", ".join(draft["flagged_bills_in_figures"]))
    for p in draft["pending_bills"]:
        st.write(f"**Pending:** {p['image']} ({p['why']})")
    rt = draft.get("rate_table") or {}
    if rt.get("warning"):
        st.warning(f"GST slabs: {rt['warning']}")
    if rt.get("verified"):
        st.caption(f"GST slabs: {rt['status']}, verified on {rt['verified_on']} through Olostep against the "
                   f"{rt['source']}.")
        sources_file = ROOT / "data" / "rate_sources.json"
        with st.expander("Rate sources: every slab checked against the official chart (via Olostep)"):
            rec = json.loads(sources_file.read_text())
            st.write(f"Source: [{rec['source_url'].split('/')[-1].replace('%20', ' ')}]({rec['source_url']})  \n"
                     f"Fetched {rec['fetched_at']} via {rec['fetched_via']}. Rows parsed: {rec['rows_parsed']}.")
            st.dataframe(pd.DataFrame([{"Item": r["item"], "HSN": r["hsn"], "Our slab %": r["our_slab"],
                                        "Chart rates % for this HSN": ", ".join(map(str, r["chart_rates_for_heading"])),
                                        "Result": r["status"]} for r in rec["results"]]), hide_index=True)
            st.caption(rec["note"])
    with st.expander("Simplifications in this model"):
        st.write("\n".join(f"- {s}" for s in draft["simplifications"]))

# ----------------------------------------------------------- review queue ----

with tab_review:
    items = ledger.review_items(month)
    st.write(f"**{len(items)} bills waiting for a human.** *Approve* accepts the bill exactly as printed and posts "
             f"it; *Reject* keeps it out of the figures; *Correct fields before approving* fixes what the agent misread "
             f"(GST and totals are recalculated, the original reading is kept). The draft updates straight away.")
    for item in items:
        entry = gst.classify_review(item, client)
        bill = json.loads(item["payload"])
        with st.expander(f"{item['image']}  |  {item['kind'] or 'unknown direction'}  |  {', '.join(item['codes'])}"):
            left, right = st.columns([1, 2])
            image_path = BILLS_DIR / item["image"]
            if image_path.exists():
                left.image(str(image_path))
            right.markdown("**Why it was flagged**\n" + "\n".join(f"- {r}" for r in item["reasons"]))
            right.write(f"Invoice {bill['invoice_no']} | {bill['date']} | {bill['seller_name']} to {bill['buyer_name']} | "
                        f"printed total Rs. {bill['total']:,.2f} | confidence {bill['confidence']}")
            right.write(f"**In the draft now:** {entry.treatment.replace('_', ' ')}. {entry.note}")
            right.dataframe(pd.DataFrame(bill["lines"])[["item_name", "qty", "rate", "gst_rate", "amount"]],
                            hide_index=True)
            a, r = right.columns(2)
            if a.button("Approve (accept as printed)", key=f"approve_{item['id']}"):
                try:
                    ledger.approve_review(item["id"])
                    st.session_state["flash"] = ("ok", f"{item['image']} approved and posted. Draft recalculated.")
                except ValueError as e:
                    st.session_state["flash"] = ("error", str(e))
                st.rerun()
            if r.button("Reject", key=f"reject_{item['id']}"):
                try:
                    ledger.reject_review(item["id"])
                    st.session_state["flash"] = ("ok", f"{item['image']} rejected. Draft recalculated.")
                except ValueError as e:
                    st.session_state["flash"] = ("error", str(e))
                st.rerun()
            # Edit-then-approve. (Streamlit does not nest expanders, so a checkbox opens the form.)
            if right.checkbox("Correct fields before approving", key=f"editing_{item['id']}"):
                with right.form(f"edit_{item['id']}"):
                    st.caption("Type what the bill really says. Taxable value, CGST/SGST/IGST, round-off and the "
                               "total are recalculated for you.")
                    head = {f: st.text_input(f, value=bill[f], key=f"{f}_{item['id']}") for f in correct.HEADER_FIELDS}
                    lines_df = st.data_editor(pd.DataFrame(bill["lines"])[list(correct.LINE_FIELDS)], hide_index=True,
                                              key=f"lines_{item['id']}",
                                              use_container_width=True)
                    go = st.form_submit_button("Approve with corrections")
                if go:
                    fixes = {f: v for f, v in head.items() if v != bill[f]}
                    line_fixes = []
                    for i, row in enumerate(lines_df.to_dict("records")):
                        changed = {k: row[k] for k in correct.LINE_FIELDS if row[k] != bill["lines"][i][k]}
                        if changed:
                            line_fixes.append({"index": i, **changed})
                    if line_fixes:
                        fixes["lines"] = line_fixes
                    try:
                        change = correct.apply_corrections(ExtractedBill.model_validate_json(item["payload"]), fixes,
                                                           client, month)
                        ledger.approve_review(item["id"], correction=change)
                        warn = "; ".join(i.message for i in change["remaining_issues"])
                        st.session_state["flash"] = ("ok", f"{item['image']} approved with {len(change['changes'])} "
                                                           f"changes. GST and totals recalculated; the original reading is kept."
                                                           + (f" Still flagged: {warn}" if warn else ""))
                    except ValueError as e:
                        st.session_state["flash"] = ("error", str(e))
                    st.rerun()
    decided = ledger.decided_reviews(month)
    if decided:
        st.subheader("Decided")
        st.dataframe(pd.DataFrame(decided).assign(codes=lambda d: d["codes"].map(", ".join)), hide_index=True)

# ------------------------------------------------------------------ trace ----

with tab_trace:
    trace_file = TRACE_DIR / f"{month}.jsonl"
    live = st.toggle("Live: refresh every 2 seconds", value=running)

    def render_trace():
        if not trace_file.exists():
            st.info("No trace yet. Run the agent first.")
            return
        rows = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
        df = pd.DataFrame(rows)
        if df.empty:
            st.info("Trace is empty.")
            return
        only = st.text_input("Filter by bill (e.g. B027)", key="trace_filter")
        if only:
            df = df[df["image"].str.contains(only, case=False)]
        st.caption(f"{len(df)} steps. Each row: which tool ran, on which bill, what came out, how long it took.")
        st.dataframe(df[["ts", "image", "step", "tool", "output", "duration_ms", "model"]].tail(300), hide_index=True)

    st.fragment(run_every="2s" if live else None)(render_trace)()

# ---------------------------------------------------------- owner summary ----

with tab_summary:
    st.write("Gemini writes this from the computed numbers only. Every money figure in the text is checked "
             "against the draft; if it invents one, a plain version is shown instead.")
    if st.button("Write the owner summary"):
        if ai_limiter().allow():
            with st.spinner("Writing..."):
                st.session_state["summary"] = summary.owner_summary(draft, cache_dir=DRAFTS_DIR)
        else:
            st.session_state["summary"] = {"text": summary.template_summary(draft), "source": "template", "model": "",
                                           "note": "the demo's hourly limit for AI calls is used up; plain version shown"}
    result = st.session_state.get("summary")
    if result:
        st.info(result["text"])
        st.caption(f"Source: {result['source']}" + (f" ({result['model']})" if result["model"] else "")
                   + f". {result['note']}")
    with st.expander("The numbers given to the model"):
        st.json(summary.build_facts(draft))

# ------------------------------------------------------------------ evals ----

with tab_evals:
    files = sorted(RESULTS_DIR.glob("v*.json"))
    if not files:
        st.info("No eval results yet. Run:  python evals/run_evals.py --version v1")
    else:
        results = [json.loads(f.read_text()) for f in files]
        cols = [("version", "version"), ("field_accuracy_raw_pct", "fields raw %"),
                ("field_accuracy_final_pct", "fields final %"), ("gst_exact_all", "GST exact (all)"),
                ("gst_exact_auto_only", "GST exact (auto only)"), ("pending_bills", "pending"),
                ("data_errors_caught", "data errors caught"), ("data_error_right_reason_pct", "right reason %"),
                ("image_defect_pass", "image defects ok"), ("false_flags", "false flags"),
                ("review_rate_pct", "review rate %"), ("failed_bills", "failed"), ("avg_latency_s", "latency s")]
        st.dataframe(pd.DataFrame([{title: ({"version": r["version"], **r["metrics"]}).get(key) for key, title in cols}
                                   for r in results]).astype(str), hide_index=True)
        for r in results:
            cfg = r["config"]
            st.write(f"**{r['version']}**: {r.get('notes') or 'no notes'}  \n"
                     f"models {cfg['models']}, confidence threshold {cfg['min_confidence']}, "
                     f"second look {'on' if cfg.get('second_look', True) else 'off'}, "
                     f"second opinion {'on' if cfg.get('second_opinion') else 'off'}")
        latest = results[-1]
        st.subheader(f"Top failure causes in {latest['version']}")
        st.caption("Pending bills are left out of the figures on purpose: the agent will not guess what it cannot "
                   "read. 'GST exact (auto only)' checks the bills it handled without a human.")
        for c in latest["failure_causes"][:5] or [{"count": 0, "cause": "none"}]:
            st.write(f"- x{c['count']}  {c['cause']}")
        with st.expander("Per-bill results"):
            st.dataframe(pd.DataFrame(latest["details"]["per_bill"]).astype(str), hide_index=True)

# ------------------------------------------------------------ check a bill ----

with tab_check:
    st.write("Send one bill image through the same reader and checks the agent uses. It shows what *would* "
             "happen. **Nothing is posted to the ledger.**")
    used = st.session_state.get("checks_used", 0)
    left = MAX_CHECKS - used
    counter = st.empty()

    def show_counter(n: int) -> None:       # redrawn after a check, so the number never lags by one
        counter.caption(f"{n} of {MAX_CHECKS} checks left in this session. Images only (PNG or JPG), up to 5 MB. "
                        "The reading is done by an AI model, so it takes a few seconds.")

    show_counter(left)
    source = st.radio("Which bill?", ["Upload an image", "Use a sample bill"], horizontal=True, key="check_source")
    data, is_sample = None, False
    if source == "Upload an image":
        up = st.file_uploader("Bill image", type=["png", "jpg", "jpeg"], key="check_upload")
        if up is not None:
            data = up.getvalue()
    else:
        pick = st.selectbox("Sample bill", list(demo.SAMPLES), format_func=lambda b: f"{b}: {demo.SAMPLES[b]}")
        sample_path = demo.DEMO_BILLS / f"{pick}.png"
        if sample_path.exists():
            data, is_sample = sample_path.read_bytes(), True
            st.image(data, width=280)
        st.caption("Sample bills are already in the demo ledger, so the duplicate check is skipped for them.")
    if st.button("Check this bill", disabled=data is None or left <= 0):
        try:
            if len(data) > MAX_UPLOAD_BYTES:
                raise ExtractError("That image is larger than 5 MB.")
            check.require_image(data)                         # cheap local guard: no AI call yet
            if not ai_limiter().allow():
                raise llm.LLMError("The demo has reached its hourly limit for AI reads. Please try again later.")
            st.session_state["checks_used"] = used + 1        # counts only real images that reach the AI
            show_counter(left - 1)
            with st.spinner("Reading the bill..."):
                found = check.check_bill_bytes(data, client, month, None if is_sample else ledger.is_duplicate)
        except (ExtractError, llm.LLMError) as e:
            st.error(str(e))
        else:
            (st.success if found.outcome == "would_post" else st.warning)(
                "Would be posted to the ledger." if found.outcome == "would_post"
                else "Would go to the review queue.")
            st.write(f"Invoice **{found.invoice_no}** | {found.date} | seller {found.seller_gstin} | "
                     f"buyer {found.buyer_gstin or '(none)'} | printed total Rs. {found.printed_total:,.2f} | "
                     f"confidence {found.confidence:.2f} | {found.kind or 'direction unknown'}")
            for issue in found.issues:
                st.write(f"- **{issue.code}**: {issue.message}")
            for note in found.repairs:
                st.caption(f"Repair applied: {note}")
            st.caption("Nothing was posted.")

ledger.close()
