"""Send an approved reminder. Nothing is sent unless a person clicked Approve."""
from email.message import EmailMessage
import os
import smtplib
import ssl
import threading

from database import get_connection, mark_draft_sent, record_customer_response

_send_lock = threading.Lock()  # stops two browser tabs sending the same draft


class DispatchError(Exception):
    pass


def is_dry_run() -> bool:
    # Real email only when DRY_RUN is explicitly "false".
    return os.getenv("DRY_RUN", "true").strip().lower() != "false"


def _smtp_send(message: EmailMessage) -> None:
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "")
    password = os.getenv("SMTP_PASSWORD", "")
    if not user or not password:
        raise DispatchError("Set SMTP_USER and SMTP_PASSWORD in .env")
    with smtplib.SMTP(host, port, timeout=20) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(user, password)
        server.send_message(message)


def approve_and_send(draft_id: int, subject: str, body: str, db_path: str) -> str:
    """Send one pending draft and record it. Returns the recipient address."""
    subject, body = subject.strip(), body.strip()
    if not subject or not body:
        raise DispatchError("Subject and body cannot be empty")

    with _send_lock:
        with get_connection(db_path) as conn:
            row = conn.execute(
                """
                SELECT h.approval_status, i.status, i.customer_email
                FROM followup_history h JOIN invoices i USING (invoice_id)
                WHERE h.id = ?;
                """,
                (draft_id,),
            ).fetchone()
        if row is None or row["approval_status"] != "Pending":
            raise DispatchError("This draft was already actioned")
        if row["status"].lower() == "paid":
            raise DispatchError("Invoice is already paid. Reject this draft.")

        # Use the invoice's current address, which may have been corrected since drafting.
        recipient = row["customer_email"]
        dry_run = is_dry_run()
        if not dry_run:
            try:
                message = EmailMessage()
                message["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER", "")
                message["To"] = recipient
                message["Subject"] = subject
                message.set_content(body)
                _smtp_send(message)
            except (OSError, ValueError, smtplib.SMTPException) as exc:
                raise DispatchError(f"Email not sent: {exc}") from exc

        mark_draft_sent(draft_id, subject, body, db_path=db_path)
        if dry_run:
            record_customer_response(draft_id, "DRY RUN: no email was sent", db_path=db_path)
    return recipient
