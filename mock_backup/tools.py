"""
tools.py (Local Mock Harness for Member 2)
Provides `run_file_validation_summary` and `get_eligible_overdue_invoices`
against SQLite (`receivables.db`) so Member 2 can test `crew.py` without `--mock`.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime
from typing import Any

import pandas as pd

from database import get_connection, init_db, list_all_invoices, upsert_invoices

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _parse_iso_date(val: Any) -> date | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s[:10]).date()
    except ValueError:
        return None


def _classify_tone(days_overdue: int) -> str:
    if days_overdue <= 7:
        return "Polite"
    if days_overdue <= 15:
        return "Firm"
    return "Urgent"


def run_file_validation_summary(file_path: str, db_path: str | None = None) -> dict[str, Any]:
    """
    Contract hook called by Member 2's `invoice_validation_summary_tool`.
    If `file_path` is provided and exists, ingests valid rows into `invoices`,
    logs invalid rows into `invalid_invoice_rows`, and returns the summary dict.
    """
    effective_db = db_path or os.getenv("DB_PATH", "receivables.db")
    init_db(effective_db)

    if not file_path or not os.path.exists(file_path):
        existing = list_all_invoices(effective_db)
        return {
            "source_file": file_path or effective_db,
            "valid_count": len(existing),
            "invalid_count": 0,
            "valid_invoice_ids": [r["invoice_id"] for r in existing],
            "invalid_rows": [],
        }

    ext = os.path.splitext(file_path)[1].lower()
    df = pd.read_excel(file_path) if ext in {".xlsx", ".xls"} else pd.read_csv(file_path)

    valid_rows: list[dict[str, Any]] = []
    invalid_rows: list[dict[str, Any]] = []

    with get_connection(effective_db) as conn:
        for idx, rec in df.iterrows():
            row_num = int(idx) + 2  # +1 for 0-index, +1 for header row
            raw_dict = {k: (None if pd.isna(v) else v) for k, v in rec.to_dict().items()}
            errors: list[str] = []

            inv_id = str(raw_dict.get("invoice_id") or "").strip()
            cust_name = str(raw_dict.get("customer_name") or "").strip()
            cust_email = str(raw_dict.get("customer_email") or "").strip()
            currency = str(raw_dict.get("currency") or "INR").strip() or "INR"
            pay_status = str(raw_dict.get("payment_status") or "Unpaid").strip() or "Unpaid"

            if not inv_id:
                errors.append("Missing invoice_id.")
            if not cust_name:
                errors.append("Missing customer_name.")
            if not cust_email or not EMAIL_RE.match(cust_email):
                errors.append("Invalid customer_email format.")

            try:
                amount = float(raw_dict.get("amount"))
                if amount <= 0:
                    errors.append("Amount must be greater than 0.")
            except (TypeError, ValueError):
                amount = 0.0
                errors.append("Amount must be a valid positive number.")

            issue_dt = _parse_iso_date(raw_dict.get("issue_date"))
            due_dt = _parse_iso_date(raw_dict.get("due_date"))
            if issue_dt is None:
                errors.append("Invalid issue_date (expected YYYY-MM-DD).")
            if due_dt is None:
                errors.append("Invalid due_date (expected YYYY-MM-DD).")

            last_reminded_raw = raw_dict.get("last_reminded_at")
            last_reminded_str = (
                str(last_reminded_raw).strip()[:10]
                if last_reminded_raw is not None and str(last_reminded_raw).strip()
                else None
            )

            if errors:
                err_msg = "; ".join(errors)
                invalid_rows.append(
                    {
                        "row_number": row_num,
                        "raw_payload": raw_dict,
                        "validation_error": err_msg,
                    }
                )
                conn.execute(
                    """
                    INSERT INTO invalid_invoice_rows (
                        source_file, row_number, raw_payload, validation_error
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (file_path, row_num, json.dumps(raw_dict, default=str), err_msg),
                )
            else:
                valid_rows.append(
                    {
                        "invoice_id": inv_id,
                        "customer_name": cust_name,
                        "customer_email": cust_email,
                        "amount": amount,
                        "currency": currency,
                        "issue_date": issue_dt.isoformat(),
                        "due_date": due_dt.isoformat(),
                        "payment_status": pay_status,
                        "last_reminded_at": last_reminded_str,
                    }
                )
        conn.commit()

    if valid_rows:
        upsert_invoices(valid_rows, effective_db)

    return {
        "source_file": file_path,
        "valid_count": len(valid_rows),
        "invalid_count": len(invalid_rows),
        "valid_invoice_ids": [r["invoice_id"] for r in valid_rows],
        "invalid_rows": invalid_rows,
    }


def get_eligible_overdue_invoices(
    cooldown_days: int = 7,
    reference_date: str | None = None,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    """
    Contract hook called by Member 2's `eligible_overdue_invoices_tool`.
    Computes deterministic `days_overdue`, tone tier, and 7-day cooldown eligibility.
    """
    effective_db = db_path or os.getenv("DB_PATH", "receivables.db")
    init_db(effective_db)

    ref_dt = _parse_iso_date(reference_date) or date.today()
    results: list[dict[str, Any]] = []

    with get_connection(effective_db) as conn:
        invoices = conn.execute(
            """
            SELECT * FROM invoices
            WHERE payment_status IN ('Unpaid', 'Partially Paid')
            ORDER BY due_date ASC
            """
        ).fetchall()

        for inv in invoices:
            due_dt = _parse_iso_date(inv["due_date"])
            if due_dt is None or due_dt >= ref_dt:
                continue

            days_overdue = (ref_dt - due_dt).days
            tone = _classify_tone(days_overdue)

            # Check most recent sent reminder or invoice.last_reminded_at
            last_sent_row = conn.execute(
                """
                SELECT sent_at FROM followup_history
                WHERE invoice_id = ? AND approval_status = 'Sent' AND sent_at IS NOT NULL
                ORDER BY sent_at DESC LIMIT 1
                """,
                (inv["invoice_id"],),
            ).fetchone()

            last_reminded_dt = None
            if last_sent_row and last_sent_row["sent_at"]:
                last_reminded_dt = _parse_iso_date(last_sent_row["sent_at"])
            elif inv["last_reminded_at"]:
                last_reminded_dt = _parse_iso_date(inv["last_reminded_at"])

            eligible = True
            skip_reason = None

            if last_reminded_dt is not None:
                days_since_reminder = (ref_dt - last_reminded_dt).days
                if days_since_reminder < int(cooldown_days):
                    eligible = False
                    skip_reason = (
                        f"Reminded {days_since_reminder} day(s) ago (within {cooldown_days}-day cooldown)."
                    )

            results.append(
                {
                    "invoice_id": inv["invoice_id"],
                    "customer_name": inv["customer_name"],
                    "customer_email": inv["customer_email"],
                    "amount": float(inv["amount"]),
                    "currency": inv["currency"],
                    "due_date": inv["due_date"],
                    "days_overdue": int(days_overdue),
                    "tone": tone,
                    "eligible_for_reminder": eligible,
                    "skip_reason": skip_reason,
                }
            )

    return results
