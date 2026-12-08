"""
Streamlit control center for the Receivables Follow-up and Reconciliation Agent.

Architectural Note (Viva Defense):
- Streamlit renders portfolio metrics, quarantined bad rows, pending drafts, and audit logs
  from SQLite, while delegating eligibility, cooldowns, and state transitions to
  deterministic functions in `tools.py` and `database.py`.
- Human reviewers explicitly approve or reject drafts before `mailer.py` dispatches emails.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from crew import generate_followup_drafts
from database import (
    DEFAULT_DB_PATH,
    get_all_invoices,
    get_followup_audit_log,
    get_pending_drafts,
    get_validation_errors,
    init_db,
    mark_draft_sent,
    mark_invoice_paid,
    record_customer_response,
    reject_draft,
)
from mailer import send_followup_email
from tools import get_portfolio_summary, ingest_and_validate_file

load_dotenv()

st.set_page_config(
    page_title="Receivables Follow-up & Reconciliation Agent",
    page_icon="💼",
    layout="wide",
)


def _save_upload_to_temp(uploaded_file) -> Path:
    suffix = Path(uploaded_file.name).suffix.lower() or ".csv"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(uploaded_file.getbuffer())
        return Path(tmp.name)


def main() -> None:
    db_path = DEFAULT_DB_PATH
    init_db(db_path)

    st.title("Receivables Follow-up & Reconciliation Agent")
    st.caption("Deterministic SQLite ledger + CrewAI drafting + Human-in-the-loop approval")

    with st.sidebar:
        st.header("Controls")
        cooldown_days = st.slider("Reminder Cooldown (days)", min_value=1, max_value=30, value=7)
        use_custom_ref_date = st.checkbox("Use fixed reference date (for testing)", value=False)
        ref_date_input = (
            st.date_input("Reference Date", value=pd.Timestamp("2026-12-08").date())
            if use_custom_ref_date
            else None
        )

        provider_status = (
            "Groq configured"
            if os.getenv("GROQ_API_KEY", "").strip()
            else "Gemini configured"
            if (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip())
            else "No LLM key set yet"
        )
        st.info(f"LLM status: {provider_status}")

    summary = get_portfolio_summary(reference_date=ref_date_input, db_path=db_path)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Overdue Balance", f"{summary['total_overdue_amount']:,.2f}")
    m2.metric("Overdue Invoices", str(summary["overdue_count"]))
    m3.metric("Upcoming Unpaid", f"{summary['total_upcoming_unpaid_amount']:,.2f}")
    m4.metric("Total Paid", f"{summary['total_paid_amount']:,.2f}")

    tab_ingest, tab_review, tab_ledger, tab_audit = st.tabs(
        [
            "1. Upload & Quarantine",
            "2. Drafts & Approval",
            "3. Invoices & Reconciliation",
            "4. Audit Log",
        ]
    )

    with tab_ingest:
        st.subheader("Ingest CSV or XLSX Invoices")
        uploaded = st.file_uploader("Upload invoice file (.csv or .xlsx)", type=["csv", "xlsx"])
        if uploaded is not None and st.button("Validate & Import File", type="primary"):
            tmp_path = _save_upload_to_temp(uploaded)
            try:
                result = ingest_and_validate_file(
                    str(tmp_path),
                    reference_date=ref_date_input,
                    db_path=db_path,
                )
                st.success(
                    f"Batch `{result['batch_id']}` complete — "
                    f"Valid: **{result['valid_count']}**, Invalid/Quarantined: **{result['invalid_count']}**"
                )
            except Exception as exc:
                st.error(f"Ingestion failed: {exc}")
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()

        st.subheader("Quarantined Validation Errors")
        val_errors = get_validation_errors(db_path=db_path)
        if val_errors:
            st.dataframe(pd.DataFrame(val_errors), use_container_width=True)
        else:
            st.caption("No validation errors logged yet.")

    with tab_review:
        st.subheader("Generate & Review Follow-Up Drafts")
        if st.button("Generate Drafts for Overdue Invoices", type="primary"):
            try:
                with st.spinner("Drafting follow-up emails..."):
                    generate_followup_drafts(
                        cooldown_days=cooldown_days,
                        reference_date=ref_date_input,
                        db_path=db_path,
                    )
                st.success("Pending drafts refreshed.")
                st.rerun()
            except Exception as exc:
                st.error(f"Draft generation failed: {exc}")

        pending = get_pending_drafts(db_path=db_path)
        if not pending:
            st.info("No pending drafts awaiting approval.")
        else:
            for draft in pending:
                draft_id = draft["id"]
                with st.expander(
                    f"Draft #{draft_id} | {draft['invoice_id']} — {draft['customer_name']} "
                    f"({draft['tone_level']}, {draft['days_overdue']}d overdue)",
                    expanded=True,
                ):
                    subj_val = st.text_input(
                        "Subject",
                        value=draft["subject"],
                        key=f"subj_{draft_id}",
                    )
                    body_val = st.text_area(
                        "Email Body",
                        value=draft["draft_body"],
                        height=140,
                        key=f"body_{draft_id}",
                    )
                    reject_reason = st.text_input(
                        "Rejection note (optional)",
                        value="",
                        key=f"rej_reason_{draft_id}",
                    )

                    col_approve, col_reject = st.columns(2)
                    with col_approve:
                        if st.button("Approve & Send", key=f"approve_{draft_id}", type="primary"):
                            dispatch_res = send_followup_email(
                                to_email=draft["customer_email"],
                                subject=subj_val,
                                body=body_val,
                            )
                            if dispatch_res["sent"]:
                                mark_draft_sent(
                                    draft_id=draft_id,
                                    final_subject=subj_val,
                                    final_body=body_val,
                                    db_path=db_path,
                                )
                                st.success(f"Draft #{draft_id} sent ({dispatch_res['mode']}).")
                                st.rerun()
                            else:
                                st.error(dispatch_res["detail"])

                    with col_reject:
                        if st.button("Reject Draft", key=f"reject_{draft_id}"):
                            reject_draft(
                                draft_id=draft_id,
                                reason=reject_reason or "Rejected by reviewer",
                                db_path=db_path,
                            )
                            st.warning(f"Draft #{draft_id} rejected.")
                            st.rerun()

    with tab_ledger:
        st.subheader("All Invoices")
        status_choice = st.selectbox("Filter by status", ["All", "Unpaid", "Paid"])
        filter_arg = None if status_choice == "All" else status_choice
        invoices = get_all_invoices(status_filter=filter_arg, db_path=db_path)
        if invoices:
            st.dataframe(pd.DataFrame(invoices), use_container_width=True)
        else:
            st.info("No invoices in the database yet. Upload a CSV or XLSX file in Tab 1.")

        st.subheader("Reconcile Invoice as Paid")
        unpaid_invoices = get_all_invoices(status_filter="Unpaid", db_path=db_path)
        if unpaid_invoices:
            invoice_ids = [inv["invoice_id"] for inv in unpaid_invoices]
            selected_inv = st.selectbox("Select unpaid invoice", invoice_ids)
            payment_note = st.text_input(
                "Payment / reconciliation reference",
                value="Payment received and reconciled.",
            )
            if st.button("Mark Invoice as Paid"):
                if mark_invoice_paid(selected_inv, customer_response=payment_note, db_path=db_path):
                    st.success(f"Invoice {selected_inv} marked as Paid.")
                    st.rerun()
                else:
                    st.error(f"Could not mark {selected_inv} as Paid.")
        else:
            st.caption("No unpaid invoices to reconcile.")

    with tab_audit:
        st.subheader("Follow-Up Audit Log & Customer Responses")
        audit_rows = get_followup_audit_log(db_path=db_path)
        if audit_rows:
            st.dataframe(pd.DataFrame(audit_rows), use_container_width=True)

            history_ids = [row["id"] for row in audit_rows]
            selected_hist_id = st.selectbox("Select follow-up history ID", history_ids)
            resp_note = st.text_input("Log customer reply or note", value="")
            if st.button("Save Customer Response"):
                if resp_note.strip() and record_customer_response(
                    selected_hist_id, resp_note.strip(), db_path=db_path
                ):
                    st.success(f"Response saved to history #{selected_hist_id}.")
                    st.rerun()
                else:
                    st.warning("Enter a non-empty response note first.")
        else:
            st.caption("No follow-up history records yet.")


if __name__ == "__main__":
    main()
