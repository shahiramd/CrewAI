from pathlib import Path
import tempfile

import altair as alt
from dotenv import load_dotenv
import pandas as pd
import streamlit as st
from streamlit import config

import database as db
from drafting import generate_draft
from email_dispatch import DispatchError, approve_and_send, is_dry_run
from tools import get_actionable_overdue_invoices, get_portfolio_summary, ingest_and_validate_file

# Colour theme, kept here so no separate config file is needed.
THEME = {
    "base": "light",
    "primaryColor": "#4F46E5",
    "backgroundColor": "#F7F8FC",
    "secondaryBackgroundColor": "#FFFFFF",
    "textColor": "#1F2937",
    "baseRadius": "0.75rem",
    "showWidgetBorder": True,
    "sidebar.backgroundColor": "#1E1B4B",
    "sidebar.secondaryBackgroundColor": "#312E81",
    "sidebar.textColor": "#EEF2FF",
    "sidebar.primaryColor": "#A5B4FC",
}
for name, value in THEME.items():
    config.set_option(f"theme.{name}", value)

load_dotenv()
st.set_page_config(page_title="Receivables Follow-up", page_icon="📬", layout="wide")
# The browser only picks up the theme above on the next run, so run once more.
if "theme_applied" not in st.session_state:
    st.session_state["theme_applied"] = True
    st.rerun()

# Practice runs get their own database so they never affect live reminder history.
DRY_RUN = is_dry_run()
DB = "demo.db" if DRY_RUN else "receivables.db"
db.init_db(DB)

TONE_COLORS = {"Polite": "green", "Firm": "orange", "Urgent": "red"}
TONE_ICONS = {"Polite": "🟢", "Firm": "🟠", "Urgent": "🔴"}
LABELS = {
    "invoice_id": "Invoice", "customer_name": "Customer", "customer_email": "Email",
    "amount": "Amount", "due_date": "Due date", "status": "Status",
    "days_overdue": "Days overdue", "last_reminded_at": "Last reminded",
    "tone_level": "Tone", "subject": "Subject", "approval_status": "Decision",
    "customer_response": "Notes", "actioned_at": "Actioned", "created_at": "Created",
    "row_number": "Row", "error_reason": "Problem",
}
DECISIONS = {"Pending": "Waiting", "Approved_Sent": "Approved", "Rejected": "Rejected"}


STYLE = """
<style>
.hero {background: linear-gradient(120deg, #4F46E5, #7C3AED 55%, #DB2777); color: white;
       padding: 1.8rem 2rem; border-radius: 1.2rem; margin-bottom: 1.2rem;
       box-shadow: 0 12px 30px rgba(79,70,229,.28);}
.hero h1 {color: white; margin: 0; padding: 0; font-size: 2.1rem;}
.hero p {margin: .4rem 0 0; opacity: .92;}
.cards {display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
        gap: 1rem; margin-bottom: 1.5rem;}
.card {color: white; padding: 1.1rem 1.2rem; border-radius: 1rem;
       box-shadow: 0 8px 20px rgba(30,27,75,.16); transition: transform .15s;}
.card:hover {transform: translateY(-4px);}
.card span {display: block; font-size: .9rem; opacity: .92;}
.card strong {display: block; font-size: 1.45rem; margin-top: .3rem;}
[data-testid="stSidebar"] [data-testid="stElementContainer"]:has([role="radiogroup"]),
[data-testid="stSidebar"] [data-testid="stRadio"],
[data-testid="stSidebar"] [role="radiogroup"] {width: 100% !important; align-items: stretch;}
[data-testid="stSidebar"] [role="radiogroup"] {gap: .35rem;}
[data-testid="stSidebar"] [role="radiogroup"] label > div:first-of-type:not(:only-of-type) {display: none;}
[data-testid="stSidebar"] [role="radiogroup"] label {width: 100%; padding: .55rem .8rem;
       border-radius: .7rem; transition: background .15s;}
[data-testid="stSidebar"] [role="radiogroup"] label:hover {background: rgba(255,255,255,.08);}
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) {
       background: linear-gradient(90deg, #4F46E5, #7C3AED);}
[data-testid="stExpander"] {background: white; border-radius: .9rem;
       box-shadow: 0 4px 14px rgba(30,27,75,.08);}
.hero.small {padding: 1.3rem 1.6rem;}
.steps {display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
        gap: 1rem; margin-bottom: 1.2rem;}
.step {background: white; border-radius: 1rem; padding: 1.1rem 1.2rem; border-top: 5px solid;
       box-shadow: 0 6px 18px rgba(30,27,75,.09);}
.step b {display: block; font-size: 1.05rem; margin-bottom: .25rem;}
.step span {color: #6B7280; font-size: .9rem;}
[data-testid="stFileUploaderDropzone"] {border: 2px dashed #7C3AED; padding: 2.2rem 1.5rem;
       background: linear-gradient(135deg, #EEF2FF, #FDF2F8);}
</style>
"""
st.html(STYLE)
PAGE_ICONS = {"Dashboard": "📊", "Upload": "📤", "Report": "🧾",
              "Review & send": "✉️", "Invoices": "📁", "History": "🕘"}


def page_header(title: str, subtitle: str, colors: str) -> None:
    # Only fixed text goes into this HTML, never uploaded text.
    st.markdown(
        f'<div class="hero small" style="background:linear-gradient(120deg,{colors})">'
        f"<h1>{title}</h1><p>{subtitle}</p></div>",
        unsafe_allow_html=True,
    )


def show_steps() -> None:
    steps = [
        ("📤 1. Upload", "Add your CSV or Excel file of invoices.", "#4F46E5"),
        ("✉️ 2. Review", "Generate reminders, then edit and approve them.", "#DB2777"),
        ("🕘 3. Track", "Record replies and mark invoices paid.", "#059669"),
    ]
    st.markdown(
        '<div class="steps">' + "".join(
            f'<div class="step" style="border-color:{color}"><b>{title}</b><span>{text}</span></div>'
            for title, text, color in steps
        ) + "</div>",
        unsafe_allow_html=True,
    )


def show_dashboard() -> None:
    # Only fixed text and numbers go into this HTML, never uploaded text.
    st.markdown(
        '<div class="hero"><h1>Receivables Follow-up</h1>'
        "<p>Find overdue invoices, review each reminder, and track what happens next.</p></div>",
        unsafe_allow_html=True,
    )
    totals = get_portfolio_summary(db_path=DB)
    entries = db.get_followup_audit_log(db_path=DB)
    cards = [
        ("🔥 Overdue", f"₹{totals['total_overdue_amount']:,.0f}", "#E11D48,#F97316"),
        ("⏳ Not yet due", f"₹{totals['total_upcoming_unpaid_amount']:,.0f}", "#2563EB,#06B6D4"),
        ("✅ Collected", f"₹{totals['total_paid_amount']:,.0f}", "#059669,#10B981"),
        ("📝 Drafts waiting", sum(x["approval_status"] == "Pending" for x in entries), "#7C3AED,#A855F7"),
        ("📨 " + ("Practice approvals" if DRY_RUN else "Reminders sent"),
         sum(x["approval_status"] == "Approved_Sent" for x in entries), "#DB2777,#F472B6"),
    ]
    st.markdown(
        '<div class="cards">' + "".join(
            f'<div class="card" style="background:linear-gradient(135deg,{colors})">'
            f"<span>{title}</span><strong>{value}</strong></div>"
            for title, value, colors in cards
        ) + "</div>",
        unsafe_allow_html=True,
    )

    if not db.get_all_invoices(db_path=DB):
        st.info("No invoices yet. Upload a file to see your charts.", icon="👋")
        sample = Path(__file__).parent / "sample_invoices.csv"
        if DRY_RUN and sample.exists() and st.button("Try with sample data", type="primary"):
            ingest_and_validate_file(str(sample), db_path=DB)
            flash("Sample invoices loaded")
        return

    left, right = st.columns([3, 2])
    with left.container(border=True):
        st.markdown("**Who owes the most (overdue)**")
        overdue = totals["overdue_invoices"]
        if overdue:
            data = pd.DataFrame(overdue)[["customer_name", "amount", "days_overdue", "suggested_tone"]]
            chart = alt.Chart(data).mark_bar(cornerRadiusEnd=8).encode(
                x=alt.X("sum(amount):Q", title="Amount (₹)"),
                y=alt.Y("customer_name:N", sort="-x", title=None, axis=alt.Axis(labelLimit=200)),
                color=alt.Color("suggested_tone:N", title="Tone", scale=alt.Scale(
                    domain=["Polite", "Firm", "Urgent"], range=["#10B981", "#F59E0B", "#E11D48"])),
                tooltip=[alt.Tooltip("customer_name:N", title="Customer"),
                         alt.Tooltip("amount:Q", title="Amount", format=",.2f"),
                         alt.Tooltip("days_overdue:Q", title="Days overdue")],
            ).properties(height=280).configure_legend(orient="bottom")
            st.altair_chart(chart, width="stretch")
        else:
            st.success("Nothing is overdue 🎉")
    with right.container(border=True):
        st.markdown("**Where the money is**")
        money = pd.DataFrame({
            "State": ["Overdue", "Not yet due", "Collected"],
            "Amount": [totals["total_overdue_amount"], totals["total_upcoming_unpaid_amount"],
                       totals["total_paid_amount"]],
        })
        donut = alt.Chart(money).mark_arc(innerRadius=65, cornerRadius=6, padAngle=0.02).encode(
            theta="Amount:Q",
            color=alt.Color("State:N", title=None, scale=alt.Scale(
                domain=money["State"].tolist(), range=["#E11D48", "#2563EB", "#10B981"])),
            tooltip=["State", alt.Tooltip("Amount:Q", format=",.2f")],
        ).properties(height=280).configure_legend(orient="bottom")
        st.altair_chart(donut, width="stretch")


def flash(message: str) -> None:
    st.session_state["flash"] = message
    st.rerun()


def show_table(rows: list, columns: list) -> None:
    frame = pd.DataFrame(rows)[columns]
    for col in ("last_reminded_at", "created_at", "actioned_at"):
        if col in frame:
            times = pd.to_datetime(frame[col], utc=True, format="ISO8601")
            frame[col] = times.dt.tz_convert("Asia/Kolkata").dt.strftime("%d %b %Y, %H:%M").fillna("—")
    if "due_date" in frame:
        frame["due_date"] = pd.to_datetime(frame["due_date"]).dt.strftime("%d %b %Y")
    if "approval_status" in frame:
        frame["approval_status"] = frame["approval_status"].replace(DECISIONS)
    if "customer_response" in frame:
        frame["customer_response"] = frame["customer_response"].fillna("—")
    frame = frame.rename(columns=LABELS)
    formats = {"Amount": "₹{:,.2f}"} if "Amount" in frame else {}
    st.dataframe(frame.style.format(formats, na_rep="—"), hide_index=True, width="stretch")


with st.sidebar:
    st.title("📬 Follow-up")
    st.caption("Accounts receivable assistant")
    page = st.radio(
        "Go to", list(PAGE_ICONS), format_func=lambda name: f"{PAGE_ICONS[name]}  {name}",
        label_visibility="collapsed",
    )
    st.divider()
    if DRY_RUN:
        st.markdown(":blue-badge[Practice mode]")
        st.caption("No email is sent. Set DRY_RUN=false in .env to send for real.")
    else:
        st.markdown(":red-badge[Live mode]")
        st.caption("Approve sends a real email.")

if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"), icon="✅")

if page == "Dashboard":
    show_dashboard()

elif page == "Upload":
    page_header("📤 Upload receivables", "Drop in a CSV or Excel file to find what is overdue.",
                "#4F46E5,#06B6D4")
    show_steps()
    uploaded = st.file_uploader("Receivables file", type=["csv", "xlsx"], label_visibility="collapsed")
    if uploaded and st.button("Import file", type="primary"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("upload" + Path(uploaded.name).suffix.lower())
            path.write_bytes(uploaded.getvalue())
            try:
                st.session_state["import"] = (DB, ingest_and_validate_file(str(path), db_path=DB))
            except Exception as exc:  # show bad files to the user instead of a traceback
                st.session_state.pop("import", None)
                st.error(f"Could not import: {exc}")
    saved_db, result = st.session_state.get("import", (None, None))
    if saved_db == DB:
        st.success(f"{result['valid_count']} rows imported, {result['invalid_count']} rejected")
        if result["errors"]:
            st.markdown("**Rows to fix**")
            show_table(result["errors"], ["row_number", "invoice_id", "error_reason"])
    with st.container(border=True):
        st.markdown("**What your file should look like**")
        columns = ["invoice_id", "customer_name", "customer_email", "amount", "due_date", "status"]
        example = ["INV-001", "Example Traders", "accounts@example.com", "12500", "2026-11-30", "Unpaid"]
        st.dataframe(pd.DataFrame([example], columns=columns), hide_index=True, width="stretch")
        st.download_button("Download blank template", ",".join(columns) + "\n",
                           file_name="invoice_template.csv", mime="text/csv")

elif page == "Report":
    page_header("🧾 Payment report", "Pending and overdue payments, ready to download.", "#E11D48,#F97316")
    today = get_portfolio_summary(db_path=DB)["overdue_invoices"]
    overdue_days = {x["invoice_id"]: x["days_overdue"] for x in today}
    pending = [
        {**x, "days_overdue": overdue_days.get(x["invoice_id"], 0),
         "status": "Overdue" if x["invoice_id"] in overdue_days else "Not yet due"}
        for x in db.get_all_invoices(db_path=DB) if x["status"] != "Paid"
    ]
    if not pending:
        st.info("No pending payments.")
    else:
        pending.sort(key=lambda x: (-x["days_overdue"], x["due_date"]))
        columns = ["customer_name", "invoice_id", "amount", "due_date", "days_overdue", "status"]
        show_table(pending, columns)
        report = pd.DataFrame(pending)[columns].rename(columns=LABELS)
        # Stop spreadsheet apps from running uploaded text as a formula.
        for col in ("Customer", "Invoice"):
            report[col] = report[col].map(lambda v: "'" + v if v.startswith(("=", "+", "-", "@")) else v)
        st.download_button(
            "Download report (CSV)", report.to_csv(index=False).encode("utf-8-sig"),
            file_name="pending_payments.csv", mime="text/csv", type="primary",
        )

elif page == "Review & send":
    page_header("✉️ Review & send", "Nothing is sent until you approve it.", "#7C3AED,#DB2777")
    left, right = st.columns([1, 3], vertical_alignment="bottom")
    cooldown = left.number_input("Days between reminders", 0, 90, 7)
    actionable = get_actionable_overdue_invoices(cooldown_days=cooldown, db_path=DB)
    if right.button(f"Generate drafts ({len(actionable)})", disabled=not actionable, type="primary"):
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
        st.info("No drafts waiting. Import a file, then generate drafts.")
    for draft in drafts:
        i, tone = draft["id"], draft["tone_level"]
        label = (f"{TONE_ICONS.get(tone, '⚪')} **{draft['invoice_id']}** · "
                 f"{draft['customer_name']} · {draft['days_overdue']} days overdue")
        with st.expander(label):
            st.markdown(f":{TONE_COLORS.get(tone, 'gray')}-badge[{tone}] To: {draft['customer_email']}")
            # The DB name is part of each key so practice and live edits never mix.
            subject = st.text_input("Subject", draft["subject"], key=f"{DB}-subject-{i}")
            body = st.text_area("Message", draft["draft_body"], height=260, key=f"{DB}-body-{i}")
            reason = st.text_input("Rejection reason (optional)", key=f"{DB}-reason-{i}")
            send_col, reject_col, _ = st.columns([1, 1, 3])
            if send_col.button("Approve & send", key=f"{DB}-send-{i}", type="primary", width="stretch"):
                try:
                    recipient = approve_and_send(i, subject, body, DB)
                except DispatchError as exc:
                    st.error(str(exc))
                else:
                    flash(f"{'Practice approval for' if DRY_RUN else 'Sent to'} {recipient}")
            if reject_col.button("Reject", key=f"{DB}-reject-{i}", width="stretch"):
                db.reject_draft(i, reason, db_path=DB)
                flash(f"Rejected draft for {draft['invoice_id']}")

elif page == "Invoices":
    page_header("📁 Invoices", "Every invoice and its current status.", "#2563EB,#06B6D4")
    invoices = get_portfolio_summary(db_path=DB)["overdue_invoices"]
    days_now = {x["invoice_id"]: x["days_overdue"] for x in invoices}
    invoices = db.get_all_invoices(db_path=DB)
    if not invoices:
        st.info("No invoices yet. Import a file first.")
    else:
        for x in invoices:
            x["days_overdue"] = days_now.get(x["invoice_id"], 0)  # as of today
        show_table(invoices, ["invoice_id", "customer_name", "customer_email", "amount",
                              "due_date", "status", "days_overdue", "last_reminded_at"])
        unpaid = [x["invoice_id"] for x in invoices if x["status"] != "Paid"]
        if unpaid:
            left, right = st.columns([2, 3], vertical_alignment="bottom")
            chosen = left.selectbox("Mark an invoice as paid", unpaid)
            if right.button("Mark paid"):
                db.mark_invoice_paid(chosen, db_path=DB)
                flash(f"{chosen} marked as paid")

else:
    page_header("🕘 History", "Past reminders, decisions and customer replies.", "#059669,#10B981")
    log = db.get_followup_audit_log(db_path=DB)
    if log:
        show_table(log, ["invoice_id", "customer_name", "tone_level", "subject",
                         "approval_status", "customer_response", "created_at", "actioned_at"])
        sent = {x["id"]: x for x in log if x["approval_status"] == "Approved_Sent"}
        if sent:
            st.markdown("**Record a customer response**")
            with st.form("response", clear_on_submit=True):
                chosen = st.selectbox(
                    "Reminder", list(sent),
                    format_func=lambda i: f"{sent[i]['invoice_id']} · {sent[i]['customer_name']} (#{i})",
                )
                note = st.text_input("What did the customer say?")
                if st.form_submit_button("Save response", type="primary"):
                    if not note.strip():
                        st.error("Type the response first")
                    else:
                        # Keep earlier notes instead of overwriting them.
                        notes = [sent[chosen]["customer_response"], note.strip()]
                        db.record_customer_response(chosen, " | ".join(filter(None, notes)), db_path=DB)
                        flash("Response saved")
    else:
        st.info("No reminders yet.")