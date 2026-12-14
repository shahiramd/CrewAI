"""Placeholder for the CrewAI drafting engine (teammate's branch).

To plug in the real one, replace the body of generate_draft() and keep the
same input (an invoice dict) and output (subject, body).
"""
from typing import Any

_OPENERS = {
    "Polite": ("Friendly reminder", "This is a gentle reminder that"),
    "Firm": ("Payment overdue", "Our records show that"),
    "Urgent": ("Urgent payment required", "Despite the due date having passed,"),
}


def generate_draft(invoice: dict[str, Any]) -> tuple[str, str]:
    subject_prefix, opener = _OPENERS[invoice["suggested_tone"]]
    subject = f"{subject_prefix}: invoice {invoice['invoice_id']}"
    body = (
        f"Dear {invoice['customer_name']},\n\n"
        f"{opener} invoice {invoice['invoice_id']} for INR {invoice['amount']:,.2f}, "
        f"due on {invoice['due_date']}, is {invoice['days_overdue']} day(s) overdue.\n\n"
        "Please arrange payment, or reply with the expected payment date. "
        "If you have already paid, please share the transaction reference.\n\n"
        "Regards,\nAccounts Receivable Team"
    )
    return subject, body
