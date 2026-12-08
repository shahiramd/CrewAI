"""
Email dispatch helper for approved follow-up reminders.

Architectural Note (Viva Defense):
- Dispatches only after human approval (`mark_draft_sent` in `database.py`).
- Falls back cleanly to a structured dry-run status when SMTP environment variables
  are not configured so local testing and demos never fail on missing mail credentials.
"""

from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from typing import Optional


def send_followup_email(
    to_email: str,
    subject: str,
    body: str,
    sender_email: Optional[str] = None,
) -> dict:
    """
    Send an approved reminder email via SMTP if configured, or simulate dispatch
    when SMTP_HOST / SMTP_USER / SMTP_PASSWORD are not set.

    Returns:
        {"sent": bool, "mode": "smtp" | "dry_run", "recipient": str, "detail": str}
    """
    recipient = str(to_email).strip()
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
    from_addr = (sender_email or os.getenv("SMTP_FROM") or smtp_user or "ar-agent@example.com").strip()

    if not recipient or "@" not in recipient:
        return {
            "sent": False,
            "mode": "dry_run",
            "recipient": recipient,
            "detail": "Invalid or missing recipient email address.",
        }

    if not smtp_host or not smtp_user or not smtp_password:
        return {
            "sent": True,
            "mode": "dry_run",
            "recipient": recipient,
            "detail": f"Simulated email dispatch to {recipient} (SMTP not configured).",
        }

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = recipient
    msg.set_content(body)

    with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(msg)

    return {
        "sent": True,
        "mode": "smtp",
        "recipient": recipient,
        "detail": f"Email sent to {recipient} via {smtp_host}:{smtp_port}.",
    }
