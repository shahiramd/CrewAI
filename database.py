from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_connection(db_path: str = "receivables.db"):
    conn = sqlite3.connect(
        db_path,
        timeout=15.0,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str = "receivables.db") -> None:
    schema_sql = """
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
    );

    CREATE TABLE IF NOT EXISTS validation_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        row_number INTEGER NOT NULL,
        raw_data TEXT NOT NULL,
        error_reason TEXT NOT NULL,
        logged_at TEXT NOT NULL
    );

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
    );

    CREATE INDEX IF NOT EXISTS idx_invoices_status_overdue
        ON invoices(status, days_overdue);

    CREATE INDEX IF NOT EXISTS idx_validation_errors_batch
        ON validation_errors(batch_id);

    CREATE INDEX IF NOT EXISTS idx_followup_invoice_approval
        ON followup_history(invoice_id, approval_status);
    """
    with get_connection(db_path) as conn:
        conn.executescript(schema_sql)


def upsert_invoice(invoice_data: dict[str, Any], db_path: str = "receivables.db") -> None:
    now_iso = _utc_now_iso()
    incoming_status = str(invoice_data.get("status", "Unpaid")).strip() or "Unpaid"
    incoming_days_overdue = int(invoice_data.get("days_overdue", 0))
    if incoming_status.lower() == "paid":
        incoming_status = "Paid"
        incoming_days_overdue = 0

    sql = """
    INSERT INTO invoices (
        invoice_id,
        customer_name,
        customer_email,
        amount,
        due_date,
        status,
        days_overdue,
        last_reminded_at,
        updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(invoice_id) DO UPDATE SET
        customer_name = excluded.customer_name,
        customer_email = excluded.customer_email,
        amount = excluded.amount,
        due_date = excluded.due_date,
        status = CASE
            WHEN invoices.status = 'Paid' THEN 'Paid'
            ELSE excluded.status
        END,
        days_overdue = CASE
            WHEN invoices.status = 'Paid' THEN 0
            ELSE excluded.days_overdue
        END,
        last_reminded_at = COALESCE(invoices.last_reminded_at, excluded.last_reminded_at),
        updated_at = excluded.updated_at;
    """
    params = (
        str(invoice_data["invoice_id"]).strip(),
        str(invoice_data["customer_name"]).strip(),
        str(invoice_data["customer_email"]).strip(),
        float(invoice_data["amount"]),
        str(invoice_data["due_date"]).strip(),
        incoming_status,
        incoming_days_overdue,
        invoice_data.get("last_reminded_at"),
        now_iso,
    )
    with get_connection(db_path) as conn:
        conn.execute(sql, params)


def log_validation_error(
    batch_id: str,
    row_number: int,
    raw_data: str,
    error_reason: str,
    db_path: str = "receivables.db",
) -> None:
    sql = """
    INSERT INTO validation_errors (
        batch_id,
        row_number,
        raw_data,
        error_reason,
        logged_at
    ) VALUES (?, ?, ?, ?, ?);
    """
    with get_connection(db_path) as conn:
        conn.execute(
            sql,
            (
                batch_id,
                int(row_number),
                raw_data,
                error_reason,
                _utc_now_iso(),
            ),
        )


def get_all_invoices(
    status_filter: str | None = None,
    db_path: str = "receivables.db",
) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        if status_filter:
            rows = conn.execute(
                """
                SELECT * FROM invoices
                WHERE LOWER(status) = LOWER(?)
                ORDER BY days_overdue DESC, invoice_id ASC;
                """,
                (status_filter.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM invoices
                ORDER BY days_overdue DESC, invoice_id ASC;
                """
            ).fetchall()
    return [dict(row) for row in rows]


def get_validation_errors(
    batch_id: str | None = None,
    db_path: str = "receivables.db",
) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        if batch_id:
            rows = conn.execute(
                """
                SELECT * FROM validation_errors
                WHERE batch_id = ?
                ORDER BY row_number ASC, id ASC;
                """,
                (batch_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM validation_errors
                ORDER BY id DESC;
                """
            ).fetchall()
    return [dict(row) for row in rows]


def has_pending_draft(invoice_id: str, db_path: str = "receivables.db") -> bool:
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM followup_history
            WHERE invoice_id = ? AND approval_status = 'Pending'
            LIMIT 1;
            """,
            (invoice_id.strip(),),
        ).fetchone()
    return row is not None


def save_pending_draft(
    draft_data: dict[str, Any],
    db_path: str = "receivables.db",
) -> int:
    invoice_id = str(draft_data["invoice_id"]).strip()
    now_iso = _utc_now_iso()

    with get_connection(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id FROM followup_history
            WHERE invoice_id = ? AND approval_status = 'Pending'
            ORDER BY id ASC
            LIMIT 1;
            """,
            (invoice_id,),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])

        inv_row = conn.execute(
            """
            SELECT customer_name, customer_email, days_overdue
            FROM invoices
            WHERE invoice_id = ?;
            """,
            (invoice_id,),
        ).fetchone()

        customer_name = str(
            draft_data.get("customer_name")
            or (inv_row["customer_name"] if inv_row else "")
        ).strip()
        customer_email = str(
            draft_data.get("customer_email")
            or (inv_row["customer_email"] if inv_row else "")
        ).strip()
        days_overdue = int(
            draft_data.get("days_overdue")
            if draft_data.get("days_overdue") is not None
            else (inv_row["days_overdue"] if inv_row else 0)
        )

        cursor = conn.execute(
            """
            INSERT INTO followup_history (
                invoice_id,
                customer_name,
                customer_email,
                days_overdue,
                tone_level,
                subject,
                draft_body,
                approval_status,
                customer_response,
                created_at,
                actioned_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', NULL, ?, NULL);
            """,
            (
                invoice_id,
                customer_name,
                customer_email,
                days_overdue,
                str(draft_data["tone_level"]).strip(),
                str(draft_data["subject"]).strip(),
                str(draft_data["draft_body"]),
                now_iso,
            ),
        )
        return int(cursor.lastrowid)


def get_pending_drafts(db_path: str = "receivables.db") -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM followup_history
            WHERE approval_status = 'Pending'
            ORDER BY days_overdue DESC, id ASC;
            """
        ).fetchall()
    return [dict(row) for row in rows]


def mark_draft_sent(
    draft_id: int,
    final_subject: str,
    final_body: str,
    db_path: str = "receivables.db",
) -> bool:
    now_iso = _utc_now_iso()
    with get_connection(db_path) as conn:
        draft_row = conn.execute(
            """
            SELECT invoice_id, approval_status
            FROM followup_history
            WHERE id = ?;
            """,
            (int(draft_id),),
        ).fetchone()
        if draft_row is None or draft_row["approval_status"] != "Pending":
            return False

        conn.execute(
            """
            UPDATE followup_history
            SET subject = ?,
                draft_body = ?,
                approval_status = 'Approved_Sent',
                actioned_at = ?
            WHERE id = ? AND approval_status = 'Pending';
            """,
            (final_subject.strip(), final_body, now_iso, int(draft_id)),
        )
        conn.execute(
            """
            UPDATE invoices
            SET last_reminded_at = ?,
                updated_at = ?
            WHERE invoice_id = ?;
            """,
            (now_iso, now_iso, draft_row["invoice_id"]),
        )
        return True


def reject_draft(
    draft_id: int,
    reason: str | None = None,
    db_path: str = "receivables.db",
) -> bool:
    now_iso = _utc_now_iso()
    note = f"[Rejected]: {reason.strip()}" if reason and reason.strip() else "[Rejected]"
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE followup_history
            SET approval_status = 'Rejected',
                actioned_at = ?,
                customer_response = CASE
                    WHEN ? != '[Rejected]' THEN ?
                    ELSE customer_response
                END
            WHERE id = ? AND approval_status = 'Pending';
            """,
            (now_iso, note, note, int(draft_id)),
        )
        return cur.rowcount > 0


def mark_invoice_paid(
    invoice_id: str,
    customer_response: str = "Payment received and reconciled.",
    db_path: str = "receivables.db",
) -> bool:
    inv_id = invoice_id.strip()
    now_iso = _utc_now_iso()
    response_text = customer_response.strip() if customer_response else "Payment received and reconciled."

    with get_connection(db_path) as conn:
        inv_cur = conn.execute(
            """
            UPDATE invoices
            SET status = 'Paid',
                days_overdue = 0,
                updated_at = ?
            WHERE invoice_id = ?;
            """,
            (now_iso, inv_id),
        )
        if inv_cur.rowcount == 0:
            return False

        conn.execute(
            """
            UPDATE followup_history
            SET approval_status = 'Rejected',
                actioned_at = ?,
                customer_response = COALESCE(customer_response, 'Auto-rejected: invoice reconciled as Paid.')
            WHERE invoice_id = ? AND approval_status = 'Pending';
            """,
            (now_iso, inv_id),
        )

        latest_history = conn.execute(
            """
            SELECT id, customer_response
            FROM followup_history
            WHERE invoice_id = ?
            ORDER BY id DESC
            LIMIT 1;
            """,
            (inv_id,),
        ).fetchone()
        if latest_history is not None:
            merged_response = (
                f"{latest_history['customer_response']} | {response_text}"
                if latest_history["customer_response"]
                else response_text
            )
            conn.execute(
                """
                UPDATE followup_history
                SET customer_response = ?,
                    actioned_at = COALESCE(actioned_at, ?)
                WHERE id = ?;
                """,
                (merged_response, now_iso, latest_history["id"]),
            )
        return True


def record_customer_response(
    history_id: int,
    response_note: str,
    db_path: str = "receivables.db",
) -> bool:
    now_iso = _utc_now_iso()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE followup_history
            SET customer_response = ?,
                actioned_at = COALESCE(actioned_at, ?)
            WHERE id = ?;
            """,
            (response_note.strip(), now_iso, int(history_id)),
        )
        return cur.rowcount > 0


def get_followup_audit_log(db_path: str = "receivables.db") -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM followup_history
            ORDER BY id DESC;
            """
        ).fetchall()
    return [dict(row) for row in rows]