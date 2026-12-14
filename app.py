import os
from pathlib import Path
import tempfile

from dotenv import load_dotenv
import pandas as pd
import streamlit as st

import database as db
from drafting import generate_draft
from email_dispatch import DispatchError, approve_and_send, is_dry_run
from tools import get_actionable_overdue_invoices, get_portfolio_summary, ingest_and_validate_file

load_dotenv()
st.set_page_config(page_title="Receivables Follow-up", layout="wide")

# Practice runs get their own database so they never affect live reminder history.
DB = "demo.db" if is_dry_run() else "receivables.db"
db.init_db(DB)


def flash(message: str) -> None:
    st.session_state["flash"] = message
    st.rerun()


st.title("Receivables Follow-up")
if is_dry_run():
    st.info("Practice mode: no email is sent. Set DRY_RUN=false in .env to send for real.")
else:
    st.warning("Live mode: Approve sends a real email.")
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

upload_tab, review_tab, invoices_tab, history_tab = st.tabs(
    ["Upload", "Review & send", "Invoices", "History"]
)

with upload_tab:
    uploaded = st.file_uploader("Receivables file", type=["csv", "xlsx"])
    if uploaded and st.button("Import", type="primary"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("upload" + Path(uploaded.name).suffix.lower())
            path.write_bytes(uploaded.getvalue())
            try:
                st.session_state["import"] = ingest_and_validate_file(str(path), db_path=DB)
            except Exception as exc:  # show bad files to the user instead of a traceback
                st.session_state["import"] = None
                st.error(f"Could not import: {exc}")
    result = st.session_state.get("import")
    if result:
        st.success(f"{result['valid_count']} rows imported, {result['invalid_count']} rejected")
        if result["errors"]:
            st.dataframe(pd.DataFrame(result["errors"]), hide_index=True)

with review_tab:
    cooldown = st.number_input("Days to wait between reminders", 0, 90, 7)
    actionable = get_actionable_overdue_invoices(cooldown_days=cooldown, db_path=DB)
    if st.button(f"Generate drafts ({len(actionable)})", disabled=not actionable):
        for invoice in actionable:
            subject, body = generate_draft(invoice)
            db.save_pending_draft(
                {**invoice, "tone_level": invoice["suggested_tone"],
                 "subject": subject, "draft_body": body},
                db_path=DB,
            )
        flash(f"Created {len(actionable)} draft(s)")

    drafts = db.get_pending_drafts(db_path=DB)
    if not drafts:
        st.write("No drafts waiting for review.")
    for draft in drafts:
        i = draft["id"]
        label = (f"{draft['invoice_id']} · {draft['customer_name']} · "
                 f"{draft['days_overdue']} days · {draft['tone_level']}")
        with st.expander(label):
            # The DB name is part of each key so practice and live edits never mix.
            subject = st.text_input("Subject", draft["subject"], key=f"{DB}-subject-{i}")
            body = st.text_area("Message", draft["draft_body"], height=260, key=f"{DB}-body-{i}")
            reason = st.text_input("Rejection reason (optional)", key=f"{DB}-reason-{i}")
            left, right = st.columns(2)
            if left.button("Approve & send", key=f"{DB}-send-{i}", type="primary"):
                try:
                    recipient = approve_and_send(i, subject, body, DB)
                except DispatchError as exc:
                    st.error(str(exc))
                else:
                    flash(f"{'Practice approval for' if is_dry_run() else 'Sent to'} {recipient}")
            if right.button("Reject", key=f"{DB}-reject-{i}"):
                db.reject_draft(i, reason, db_path=DB)
                flash(f"Rejected draft for {draft['invoice_id']}")

with invoices_tab:
    summary = get_portfolio_summary(db_path=DB)
    a, b, c = st.columns(3)
    a.metric("Overdue", f"₹{summary['total_overdue_amount']:,.2f}")
    b.metric("Not yet due", f"₹{summary['total_upcoming_unpaid_amount']:,.2f}")
    c.metric("Paid", f"₹{summary['total_paid_amount']:,.2f}")
    invoices = db.get_all_invoices(db_path=DB)
    if invoices:
        st.dataframe(pd.DataFrame(invoices), hide_index=True)
        unpaid = [x["invoice_id"] for x in invoices if x["status"] != "Paid"]
        if unpaid:
            chosen = st.selectbox("Mark an invoice as paid", unpaid)
            if st.button("Mark paid"):
                db.mark_invoice_paid(chosen, db_path=DB)
                flash(f"{chosen} marked as paid")

with history_tab:
    log = db.get_followup_audit_log(db_path=DB)
    if log:
        st.dataframe(pd.DataFrame(log), hide_index=True)
    else:
        st.write("No reminders yet.")
