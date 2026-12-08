"""
Thread-safe SQLite storage layer for the Receivables Follow-up and Reconciliation Agent.

Architectural Note (Viva Defense):
- WAL mode (`PRAGMA journal_mode=WAL`) allows concurrent reads (e.g., Streamlit dashboard
  reads and CrewAI agent queries) alongside writes without immediate SQLITE_BUSY failures.
- Foreign keys (`PRAGMA foreign_keys=ON`) enforce relational integrity between
  `followup_history` and `invoices`.
- All payment reconciliation, draft state transitions, and idempotency guards live in
  deterministic SQL transactions rather than relying on LLM memory or prompt instructions.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

DEFAULT_DB_PATH = "receivables.db"


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_connection(db_path: str = DEFAULT_DB_PATH):
    """
    Yield a configured SQLite connection with WAL mode, foreign keys, and dict-friendly rows.

    Using a short busy_timeout and explicit commit/rollback ensures thread safety across
    Streamlit reruns, CLI/test scripts, and agent tool calls.
    """
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    """Create required tables and supporting indexes if they do not already exist."""
    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                invoice_id TEXT PRIMARY KEY,
                customer_name TEXT NOT NULL,
                customer_email TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                due_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Unpaid',
                days_overdue INTEGER NOT NULL DEFAULT 0,
                last_reminded_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS validation_errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                row_number INTEGER NOT NULL,
                raw_data TEXT NOT NULL,
                error_reason TEXT NOT NULL,
                logged_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS followup_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_email TEXT NOT NULL,
                days_overdue INTEGER NOT NULL,
                tone_level TEXT NOT NULL,
                subject TEXT NOT NULL,
                draft_body TEXT NOT NULL,
                approval_status TEXT NOT NULL DEFAULT 'Pending',
                customer_response TEXT,
                created_at TEXT NOT NULL,
                actioned_at TEXT,
                FOREIGN KEY (invoice_id) REFERENCES invoices(invoice_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_invoices_status_overdue ON invoices(status, days_overdue);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_followup_invoice_status ON followup_history(invoice_id, approval_status);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_validation_batch ON validation_errors(batch_id);"
        )


def upsert_invoice(invoice_data: dict, db_path: str = DEFAULT_DB_PATH) -> None:
    """
    Insert or update an invoice row deterministically.

    Crucially, if an invoice is already marked 'Paid', a re-uploaded CSV/XLSX will NOT
    revert its status to 'Unpaid', and `last_reminded_at` is preserved so re-uploads
    never reset reminder cooldown windows.
    """
    init_db(db_path)
    now_iso = _utc_now_iso()

    incoming_status = str(invoice_data.get("status") or "Unpaid").strip()
    incoming_overdue = 0 if incoming_status.lower() == "paid" else int(invoice_data.get("days_overdue", 0))
    last_reminded = invoice_data.get("last_reminded_at")

    params = (
        str(invoice_data["invoice_id"]).strip(),
        str(invoice_data["customer_name"]).strip(),
        str(invoice_data["customer_email"]).strip(),
        float(invoice_data["amount"]),
        str(invoice_data["due_date"]).strip(),
        incoming_status,
        incoming_overdue,
        last_reminded,
        now_iso,
    )

    sql = """
        INSERT INTO invoices (
            invoice_id, customer_name, customer_email, amount, due_date,
            status, days_overdue, last_reminded_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(invoice_id) DO UPDATE SET
            customer_name = CASE
                WHEN invoices.status = 'Paid' THEN invoices.customer_name
                ELSE excluded.customer_name
            END,
            customer_email = CASE
                WHEN invoices.status = 'Paid' THEN invoices.customer_email
                ELSE excluded.customer_email
            END,
            amount = CASE
                WHEN invoices.status = 'Paid' THEN invoices.amount
                ELSE excluded.amount
            END,
            due_date = CASE
                WHEN invoices.status = 'Paid' THEN invoices.due_date
                ELSE excluded.due_date
            END,
            status = CASE
                WHEN invoices.status = 'Paid' THEN 'Paid'
                ELSE excluded.status
            END,
            days_overdue = CASE
                WHEN invoices.status = 'Paid' THEN 0
                ELSE excluded.days_overdue
            END,
            last_reminded_at = COALESCE(invoices.last_reminded_at, excluded.last_reminded_at),
            updated_at = excluded.updated_at
    """

    with get_connection(db_path) as conn:
        conn.execute(sql, params)


def log_validation_error(
    batch_id: str,
    row_number: int,
    raw_data: Any,
    error_reason: str,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    """Record a malformed or policy-violating input row in `validation_errors`."""
    init_db(db_path)
    serialized_raw = (
        raw_data if isinstance(raw_data, str) else json.dumps(raw_data, default=str, ensure_ascii=False)
    )
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO validation_errors (batch_id, row_number, raw_data, error_reason, logged_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(batch_id), int(row_number), serialized_raw, str(error_reason), _utc_now_iso()),
        )


def get_all_invoices(
    status_filter: Optional[str] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> list[dict]:
    """Return invoices as list of dicts, optionally filtered by `status` (case-insensitive)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        if status_filter:
            rows = conn.execute(
                """
                SELECT * FROM invoices
                WHERE LOWER(status) = LOWER(?)
                ORDER BY days_overdue DESC, invoice_id ASC
                """,
                (status_filter.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM invoices
                ORDER BY days_overdue DESC, invoice_id ASC
                """
            ).fetchall()
    return [dict(row) for row in rows]


def get_validation_errors(
    batch_id: Optional[str] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> list[dict]:
    """Return quarantined row errors, optionally filtered by `batch_id`."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        if batch_id:
            rows = conn.execute(
                """
                SELECT * FROM validation_errors
                WHERE batch_id = ?
                ORDER BY row_number ASC, id ASC
                """,
                (batch_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM validation_errors
                ORDER BY id DESC
                """
            ).fetchall()
    return [dict(row) for row in rows]


def has_pending_draft(invoice_id: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    """Return True if an un-actioned ('Pending') follow-up draft exists for `invoice_id`."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM followup_history
            WHERE invoice_id = ? AND approval_status = 'Pending'
            LIMIT 1
            """,
            (str(invoice_id).strip(),),
        ).fetchone()
    return row is not None


def save_pending_draft(draft_data: dict, db_path: str = DEFAULT_DB_PATH) -> int:
    """
    Save a follow-up draft strictly with `approval_status='Pending'`.

    Idempotent per `invoice_id`: if a 'Pending' draft already exists for that invoice,
    returns its existing `id` instead of inserting duplicate pending review rows.
    """
    init_db(db_path)
    invoice_id = str(draft_data["invoice_id"]).strip()

    with get_connection(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id FROM followup_history
            WHERE invoice_id = ? AND approval_status = 'Pending'
            ORDER BY id ASC
            LIMIT 1
            """,
            (invoice_id,),
        ).fetchone()
        if existing:
            return int(existing["id"])

        inv_row = conn.execute(
            "SELECT customer_name, customer_email, days_overdue FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()

        customer_name = str(
            draft_data.get("customer_name") or (inv_row["customer_name"] if inv_row else "Unknown Customer")
        ).strip()
        customer_email = str(
            draft_data.get("customer_email") or (inv_row["customer_email"] if inv_row else "")
        ).strip()
        days_overdue = int(
            draft_data["days_overdue"]
            if "days_overdue" in draft_data and draft_data["days_overdue"] is not None
            else (inv_row["days_overdue"] if inv_row else 0)
        )
        tone_level = str(draft_data["tone_level"]).strip()
        subject = str(draft_data["subject"]).strip()
        draft_body = str(draft_data["draft_body"]).strip()
        customer_response = draft_data.get("customer_response")

        cursor = conn.execute(
            """
            INSERT INTO followup_history (
                invoice_id, customer_name, customer_email, days_overdue,
                tone_level, subject, draft_body, approval_status,
                customer_response, created_at, actioned_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, NULL)
            """,
            (
                invoice_id,
                customer_name,
                customer_email,
                days_overdue,
                tone_level,
                subject,
                draft_body,
                customer_response,
                _utc_now_iso(),
            ),
        )
        return int(cursor.lastrowid)


def get_pending_drafts(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    """Return all drafts awaiting human review (`approval_status='Pending'`)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM followup_history
            WHERE approval_status = 'Pending'
            ORDER BY days_overdue DESC, id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def mark_draft_sent(
    draft_id: int,
    final_subject: str,
    final_body: str,
    db_path: str = DEFAULT_DB_PATH,
) -> bool:
    """
    Approve and mark a pending draft as sent (`approval_status='Approved_Sent'`).

    Also records `actioned_at` and updates `invoices.last_reminded_at` so deterministic
    cooldown enforcement blocks repeat reminders for the configured cooldown window.
    """
    init_db(db_path)
    now_iso = _utc_now_iso()
    with get_connection(db_path) as conn:
        draft_row = conn.execute(
            "SELECT id, invoice_id, approval_status FROM followup_history WHERE id = ?",
            (int(draft_id),),
        ).fetchone()
        if not draft_row or draft_row["approval_status"] != "Pending":
            return False

        conn.execute(
            """
            UPDATE followup_history
            SET subject = ?,
                draft_body = ?,
                approval_status = 'Approved_Sent',
                actioned_at = ?
            WHERE id = ?
            """,
            (str(final_subject).strip(), str(final_body).strip(), now_iso, int(draft_id)),
        )
        conn.execute(
            """
            UPDATE invoices
            SET last_reminded_at = ?,
                updated_at = ?
            WHERE invoice_id = ?
            """,
            (now_iso, now_iso, draft_row["invoice_id"]),
        )
    return True


def reject_draft(
    draft_id: int,
    reason: Optional[str] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> bool:
    """Reject a pending draft (`approval_status='Rejected'`), optionally noting reason."""
    init_db(db_path)
    now_iso = _utc_now_iso()
    with get_connection(db_path) as conn:
        draft_row = conn.execute(
            "SELECT id, approval_status, customer_response FROM followup_history WHERE id = ?",
            (int(draft_id),),
        ).fetchone()
        if not draft_row or draft_row["approval_status"] != "Pending":
            return False

        updated_note = draft_row["customer_response"]
        if reason:
            rejection_note = f"Rejected: {str(reason).strip()}"
            updated_note = f"{updated_note} | {rejection_note}" if updated_note else rejection_note

        conn.execute(
            """
            UPDATE followup_history
            SET approval_status = 'Rejected',
                customer_response = ?,
                actioned_at = ?
            WHERE id = ?
            """,
            (updated_note, now_iso, int(draft_id)),
        )
    return True


def mark_invoice_paid(
    invoice_id: str,
    customer_response: str = "Payment received and reconciled.",
    db_path: str = DEFAULT_DB_PATH,
) -> bool:
    """
    Reconcile an invoice as Paid (`status='Paid'`, `days_overdue=0`).

    Auto-rejects any lingering 'Pending' drafts for `invoice_id` so stale drafts cannot
    be accidentally sent after payment arrives, and logs `customer_response` on history.
    """
    init_db(db_path)
    now_iso = _utc_now_iso()
    inv_id = str(invoice_id).strip()
    note = str(customer_response).strip() if customer_response else "Payment received and reconciled."

    with get_connection(db_path) as conn:
        inv_row = conn.execute(
            "SELECT invoice_id FROM invoices WHERE invoice_id = ?",
            (inv_id,),
        ).fetchone()
        if not inv_row:
            return False

        conn.execute(
            """
            UPDATE invoices
            SET status = 'Paid',
                days_overdue = 0,
                updated_at = ?
            WHERE invoice_id = ?
            """,
            (now_iso, inv_id),
        )

        conn.execute(
            """
            UPDATE followup_history
            SET approval_status = 'Rejected',
                customer_response = CASE
                    WHEN customer_response IS NULL OR TRIM(customer_response) = '' THEN ?
                    ELSE customer_response || ' | ' || ?
                END,
                actioned_at = COALESCE(actioned_at, ?)
            WHERE invoice_id = ? AND approval_status = 'Pending'
            """,
            (note, note, now_iso, inv_id),
        )

        latest_history = conn.execute(
            """
            SELECT id, customer_response FROM followup_history
            WHERE invoice_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (inv_id,),
        ).fetchone()
        if latest_history:
            existing_resp = latest_history["customer_response"]
            if not existing_resp or note not in existing_resp:
                merged = f"{existing_resp} | {note}" if existing_resp else note
                conn.execute(
                    "UPDATE followup_history SET customer_response = ? WHERE id = ?",
                    (merged, latest_history["id"]),
                )

    return True


def record_customer_response(
    history_id: int,
    response_note: str,
    db_path: str = DEFAULT_DB_PATH,
) -> bool:
    """Append or set a customer response note on a specific `followup_history` record."""
    init_db(db_path)
    note = str(response_note).strip()
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, customer_response FROM followup_history WHERE id = ?",
            (int(history_id),),
        ).fetchone()
        if not row:
            return False

        existing = row["customer_response"]
        final_note = f"{existing} | {note}" if existing else note
        conn.execute(
            "UPDATE followup_history SET customer_response = ? WHERE id = ?",
            (final_note, int(history_id)),
        )
    return True


def get_followup_audit_log(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    """Return full follow-up audit history ordered most-recent first."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM followup_history
            ORDER BY id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]
