"""
database.py (Local Mock Harness for Member 2)
Creates the shared `receivables.db` schema and provides `save_reminder_draft(draft)`
so Member 2 can test real SQLite persistence before Member 1's final module arrives.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

DEFAULT_DB_PATH = os.getenv("DB_PATH", "receivables.db")


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DEFAULT_DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: str | None = None) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                invoice_id       TEXT PRIMARY KEY,
                customer_name    TEXT NOT NULL,
                customer_email   TEXT NOT NULL,
                amount           REAL NOT NULL CHECK(amount > 0),
                currency         TEXT NOT NULL DEFAULT 'INR',
                issue_date       TEXT NOT NULL,
                due_date         TEXT NOT NULL,
                payment_status   TEXT NOT NULL DEFAULT 'Unpaid'
                                 CHECK(payment_status IN ('Unpaid', 'Partially Paid', 'Paid', 'Disputed')),
                last_reminded_at TEXT,
                created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS followup_history (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id       TEXT NOT NULL,
                draft_subject    TEXT NOT NULL,
                draft_body       TEXT NOT NULL,
                tone             TEXT NOT NULL CHECK(tone IN ('Polite', 'Firm', 'Urgent')),
                days_overdue     INTEGER NOT NULL DEFAULT 0,
                approval_status  TEXT NOT NULL DEFAULT 'Pending'
                                 CHECK(approval_status IN ('Pending', 'Approved', 'Rejected', 'Sent')),
                reviewer_notes   TEXT DEFAULT '',
                customer_reply   TEXT DEFAULT '',
                created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                reviewed_at      TEXT,
                sent_at          TEXT,
                FOREIGN KEY (invoice_id) REFERENCES invoices(invoice_id)
            );

            CREATE TABLE IF NOT EXISTS invalid_invoice_rows (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file      TEXT NOT NULL,
                row_number       INTEGER NOT NULL,
                raw_payload      TEXT NOT NULL,
                validation_error TEXT NOT NULL,
                logged_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_pending_invoice
            ON followup_history(invoice_id)
            WHERE approval_status = 'Pending';
            """
        )
        conn.commit()


def upsert_invoices(rows: list[dict[str, Any]], db_path: str | None = None) -> None:
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        for row in rows:
            conn.execute(
                """
                INSERT INTO invoices (
                    invoice_id, customer_name, customer_email, amount, currency,
                    issue_date, due_date, payment_status, last_reminded_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(invoice_id) DO UPDATE SET
                    customer_name = excluded.customer_name,
                    customer_email = excluded.customer_email,
                    amount = excluded.amount,
                    currency = excluded.currency,
                    issue_date = excluded.issue_date,
                    due_date = excluded.due_date,
                    payment_status = excluded.payment_status,
                    last_reminded_at = COALESCE(excluded.last_reminded_at, invoices.last_reminded_at),
                    updated_at = excluded.updated_at
                """,
                (
                    row["invoice_id"],
                    row["customer_name"],
                    row["customer_email"],
                    float(row["amount"]),
                    row.get("currency", "INR"),
                    row["issue_date"],
                    row["due_date"],
                    row.get("payment_status", "Unpaid"),
                    row.get("last_reminded_at") or None,
                    now_iso,
                    now_iso,
                ),
            )
        conn.commit()


def save_reminder_draft(draft: dict[str, Any], db_path: str | None = None) -> int:
    """
    Contract hook called by Member 2's `save_pending_reminder_draft_tool`.
    Always persists with approval_status='Pending' and prevents duplicate
    'Pending' drafts for the same invoice_id.
    """
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    invoice_id = str(draft["invoice_id"]).strip()

    with get_connection(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id FROM followup_history
            WHERE invoice_id = ? AND approval_status = 'Pending'
            LIMIT 1
            """,
            (invoice_id,),
        ).fetchone()
        if existing:
            return int(existing["id"])

        cur = conn.execute(
            """
            INSERT INTO followup_history (
                invoice_id, draft_subject, draft_body, tone,
                days_overdue, approval_status, created_at
            ) VALUES (?, ?, ?, ?, ?, 'Pending', ?)
            """,
            (
                invoice_id,
                str(draft["draft_subject"]),
                str(draft["draft_body"]),
                str(draft["tone"]),
                int(draft["days_overdue"]),
                now_iso,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_all_invoices(db_path: str | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM invoices ORDER BY due_date ASC").fetchall()
        return [dict(r) for r in rows]
