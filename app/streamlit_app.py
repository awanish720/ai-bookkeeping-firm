"""Review UI for the AI bookkeeping firm.   streamlit run app/streamlit_app.py

Five tabs: Draft (GSTR-3B-style, held credit, pending bills), Review queue (approve/reject with
the draft recalculated), Agent trace (live step log), Owner summary (Gemini words the computed
numbers), Evals (version comparison). The agent prepares; it never files."""
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import gst, summary          # noqa: E402
from tools.ledger import Ledger          # noqa: E402

HEADS = ("cgst", "sgst", "igst")
TRACE_DIR, RESULTS_DIR, BILLS_DIR = ROOT / "traces", ROOT / "evals" / "results", ROOT / "data" / "bills"

st.set_page_config(page_title="AI Bookkeeping Firm", layout="wide")
client = json.loads((ROOT / "data" / "client.json").read_text())


def total(d: dict) -> Decimal:
    return sum((Decimal(d[h]) for h in HEADS), Decimal("0"))


def head_row(label: str, d: dict) -> dict:
    return {"": label, "CGST": d["cgst"], "SGST": d["sgst"], "IGST": d["igst"], "Total": f"{total(d):.2f}"}


# ---------------------------------------------------------------- sidebar ----

st.title("AI Bookkeeping Firm")
st.caption(f"{client['name']}  |  GSTIN {client['gstin']}  |  the agent prepares, a human approves, nothing is filed")
month = st.sidebar.text_input("Month (YYYY-MM)", value="2026-11")
ledger = Ledger()
counts = ledger.counts(month)
st.sidebar.metric("Posted bills", counts["posted"])
st.sidebar.metric("In review queue", len(ledger.review_items(month)))
st.sidebar.metric("Failed to read", counts["failed"])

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
tab_draft, tab_review, tab_trace, tab_summary, tab_evals = st.tabs(
    ["Draft", "Review queue", "Agent trace", "Owner summary", "Evals"])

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
    with st.expander("Simplifications in this model"):
        st.write("\n".join(f"- {s}" for s in draft["simplifications"]))

# ----------------------------------------------------------- review queue ----

with tab_review:
    items = ledger.review_items(month)
    st.write(f"**{len(items)} bills waiting for a human.** *Approve* accepts the bill exactly as printed and posts "
             f"it; *Reject* keeps it out of the figures. The draft updates straight away.")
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
        with st.spinner("Writing..."):
            st.session_state["summary"] = summary.owner_summary(draft)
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

ledger.close()
