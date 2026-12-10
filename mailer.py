import os
import smtplib
from email.message import EmailMessage


def send_reminder_email(
    to_email: str,
    subject: str,
    body: str,
    dry_run_fallback: bool = True,
) -> tuple[bool, str]:
    """Send a reminder email via SMTP, or simulate in dry-run mode if SMTP isn't configured."""
    recipient = (to_email or "").strip()
    if not recipient or "@" not in recipient:
        return False, f"Invalid recipient email: '{to_email}'"

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    from_addr = os.getenv("SMTP_FROM", smtp_user or "collections@example.com").strip()

    if not smtp_host or not smtp_user or not smtp_pass:
        if dry_run_fallback:
            return True, f"DRY_RUN_SENT to {recipient} (SMTP env vars not set)"
        return False, "SMTP_HOST, SMTP_USER, and SMTP_PASS must be set to send email"

    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = recipient
    msg["Subject"] = (subject or "").strip()
    msg.set_content(body or "")

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, f"SENT to {recipient}"
    except Exception as exc:
        return False, f"SMTP error: {exc}"
