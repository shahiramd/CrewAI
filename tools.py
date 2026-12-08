"""
Deterministic data ingestion, validation, and accounts-receivable business rules.

Architectural Note (Viva Defense):
- Calendar arithmetic (`calculate_days_overdue`), escalation bands (`determine_tone_level`),
  cooldown enforcement (`get_actionable_overdue_invoices`), and financial totals
  (`get_portfolio_summary`) execute deterministically in Python—never via LLM prompts.
- This guarantees reproducible auditability, zero arithmetic hallucination, and strict
  human-in-the-loop (HITL) gating before any customer email is dispatched.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from database import (
    DEFAULT_DB_PATH,
    get_all_invoices,
    has_pending_draft,
    init_db,
    log_validation_error,
    upsert_invoice,
)

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

COLUMN_ALIAS_MAP: dict[str, str] = {
    # invoice_id aliases
    "invoice_id": "invoice_id",
    "invoice id": "invoice_id",
    "invoice_no": "invoice_id",
    "invoice no": "invoice_id",
    "invoice_number": "invoice_id",
    "invoice number": "invoice_id",
    "id": "invoice_id",
    # customer_name aliases
    "customer_name": "customer_name",
    "customer name": "customer_name",
    "client": "customer_name",
    "client_name": "customer_name",
    "client name": "customer_name",
    "customer": "customer_name",
    # customer_email aliases
    "customer_email": "customer_email",
    "customer email": "customer_email",
    "email": "customer_email",
    "email_address": "customer_email",
    "email address": "customer_email",
    "client_email": "customer_email",
    # amount aliases
    "amount": "amount",
    "total": "amount",
    "total_amount": "amount",
    "total amount": "amount",
    "balance": "amount",
    "balance_due": "amount",
    "balance due": "amount",
    "invoice_amount": "amount",
    # due_date aliases
    "due_date": "due_date",
    "due date": "due_date",
    "duedate": "due_date",
    "payment_due_date": "due_date",
    # optional status alias
    "status": "status",
    "payment_status": "status",
}


def _to_date(value: Any) -> Optional[date]:
    """Normalize a `date`, `datetime`, `pd.Timestamp`, or ISO/common date string to `datetime.date`."""
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none", "null"}:
        return None

    parsed = pd.to_datetime(text, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def calculate_days_overdue(
    due_date_obj: Any,
    reference_date: Optional[Any] = None,
) -> int:
    """
    Calculate deterministic days overdue relative to `reference_date` (default: today).

    Returns 0 when `reference_date <= due_date` (not yet due or due today).
    """
    due = _to_date(due_date_obj)
    if due is None:
        raise ValueError(f"Invalid due_date value: {due_date_obj!r}")

    ref = _to_date(reference_date) if reference_date is not None else date.today()
    if ref is None:
        raise ValueError(f"Invalid reference_date value: {reference_date!r}")

    delta_days = (ref - due).days
    return max(0, int(delta_days))


def determine_tone_level(days_overdue: int) -> str:
    """
    Map overdue aging buckets deterministically to escalation tone levels.

    - 1..7 days   -> 'Polite'
    - 8..21 days  -> 'Firm'
    - 22+ days    -> 'Urgent'
    """
    days = int(days_overdue)
    if days <= 7:
        return "Polite"
    if days <= 21:
        return "Firm"
    return "Urgent"


def _normalize_column_name(col: Any) -> str:
    cleaned = re.sub(r"\s+", " ", str(col).strip().lower())
    return COLUMN_ALIAS_MAP.get(cleaned, cleaned.replace(" ", "_"))


def _parse_amount(raw_amount: Any) -> Optional[float]:
    """
    Strip currency symbols (`₹`, `$`, `€`, `£`, `Rs.`, commas, whitespace) and parse float.
    Returns None if missing, non-numeric, or NaN/Inf.
    """
    if raw_amount is None:
        return None
    if isinstance(raw_amount, (int, float)) and not isinstance(raw_amount, bool):
        if pd.isna(raw_amount):
            return None
        return float(raw_amount)

    text = str(raw_amount).strip()
    if not text or text.lower() in {"nan", "none", "null", ""}:
        return None

    is_parenthesized_negative = bool(re.match(r"^\(.*\)$", text))
    cleaned = re.sub(r"(?i)(rs\.?|inr|usd|eur|gbp|[₹$€£,\s()])", "", text)
    if not cleaned:
        return None

    try:
        val = float(cleaned)
    except ValueError:
        return None

    if is_parenthesized_negative and val > 0:
        val = -val

    if pd.isna(val) or val == float("inf") or val == float("-inf"):
        return None
    return val


def _is_empty_cell(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and pd.isna(val):
        return True
    return str(val).strip() == ""


def ingest_and_validate_file(
    file_path: str,
    reference_date: Optional[Any] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> dict:
    """
    Ingest `.csv` or `.xlsx` files, normalize aliases, validate every row, upsert valid
    invoices into SQLite, and log invalid/duplicate rows into `validation_errors`.

    Returns:
        {"batch_id": str, "valid_count": int, "invalid_count": int, "errors": list[dict]}
    """
    init_db(db_path)
    batch_id = f"batch_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    path = Path(file_path)
    suffix = path.suffix.lower()

    if not path.exists():
        raise FileNotFoundError(f"Invoice file not found: {file_path}")

    if suffix == ".csv":
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    elif suffix == ".xlsx":
        df = pd.read_excel(path, dtype=str, engine="openpyxl", keep_default_na=False)
    else:
        raise ValueError(f"Unsupported file format '{suffix}'. Expected '.csv' or '.xlsx'.")

    df.columns = [_normalize_column_name(c) for c in df.columns]

    seen_invoice_ids: set[str] = set()
    valid_count = 0
    invalid_count = 0
    errors_summary: list[dict] = []

    for idx, row in df.iterrows():
        row_number = int(idx) + 2
        raw_dict = {k: v for k, v in row.to_dict().items()}

        if all(_is_empty_cell(v) for v in raw_dict.values()):
            continue

        reasons: list[str] = []

        raw_inv_id = str(raw_dict.get("invoice_id") or "").strip()
        raw_cust_name = str(raw_dict.get("customer_name") or "").strip()
        raw_cust_email = str(raw_dict.get("customer_email") or "").strip()
        raw_amount = raw_dict.get("amount")
        raw_due_date = raw_dict.get("due_date")
        raw_status = str(raw_dict.get("status") or "Unpaid").strip()

        if not raw_inv_id:
            reasons.append("Missing required field: invoice_id")
        elif raw_inv_id in seen_invoice_ids:
            reasons.append(f"Duplicate invoice_id within file: '{raw_inv_id}'")

        if not raw_cust_name:
            reasons.append("Missing required field: customer_name")

        if not raw_cust_email:
            reasons.append("Missing required field: customer_email")
        elif not EMAIL_REGEX.match(raw_cust_email):
            reasons.append(f"Invalid email format: '{raw_cust_email}'")

        parsed_amount = _parse_amount(raw_amount)
        if parsed_amount is None:
            reasons.append(f"Invalid numeric amount: '{raw_amount}'")
        elif parsed_amount <= 0:
            reasons.append(f"Amount must be positive (> 0), got: {parsed_amount}")

        parsed_due_date = _to_date(raw_due_date)
        if parsed_due_date is None:
            reasons.append(f"Unparseable due_date: '{raw_due_date}'")

        normalized_status = "Paid" if raw_status.lower() == "paid" else "Unpaid"

        if reasons:
            error_reason = "; ".join(reasons)
            log_validation_error(
                batch_id=batch_id,
                row_number=row_number,
                raw_data=raw_dict,
                error_reason=error_reason,
                db_path=db_path,
            )
            invalid_count += 1
            errors_summary.append(
                {
                    "batch_id": batch_id,
                    "row_number": row_number,
                    "invoice_id": raw_inv_id or None,
                    "error_reason": error_reason,
                }
            )
            continue

        seen_invoice_ids.add(raw_inv_id)
        days_overdue = (
            0
            if normalized_status == "Paid"
            else calculate_days_overdue(parsed_due_date, reference_date=reference_date)
        )

        upsert_invoice(
            {
                "invoice_id": raw_inv_id,
                "customer_name": raw_cust_name,
                "customer_email": raw_cust_email,
                "amount": round(float(parsed_amount), 2),
                "due_date": parsed_due_date.isoformat(),
                "status": normalized_status,
                "days_overdue": days_overdue,
            },
            db_path=db_path,
        )
        valid_count += 1

    return {
        "batch_id": batch_id,
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "errors": errors_summary,
    }


def _parse_iso_timestamp(ts_str: Optional[str]) -> Optional[datetime]:
    """Parse stored ISO-8601 timestamp into a timezone-aware UTC `datetime`."""
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_within_cooldown(
    last_reminded_at: Optional[str],
    cooldown_days: int,
    reference_date: Optional[Any] = None,
) -> bool:
    """Return True if an invoice was reminded strictly within `cooldown_days` of reference time."""
    last_dt = _parse_iso_timestamp(last_reminded_at)
    if last_dt is None or cooldown_days <= 0:
        return False

    ref_date = _to_date(reference_date) if reference_date is not None else date.today()
    if ref_date is None:
        ref_date = date.today()

    ref_dt = datetime(ref_date.year, ref_date.month, ref_date.day, 23, 59, 59, tzinfo=timezone.utc)
    elapsed_days = (ref_dt - last_dt).total_seconds() / 86400.0
    return elapsed_days < float(cooldown_days)


def get_actionable_overdue_invoices(
    cooldown_days: int = 7,
    reference_date: Optional[Any] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> list[dict]:
    """
    Return unpaid invoices that are genuinely overdue (`days_overdue > 0`), outside the
    `cooldown_days` window, and do not already have a `'Pending'` draft awaiting review.

    Sorted by `days_overdue` descending so the oldest unpaid balances surface first.
    Each returned item includes computed `tone_level` for downstream agents/UI.
    """
    init_db(db_path)
    all_invoices = get_all_invoices(status_filter="Unpaid", db_path=db_path)
    actionable: list[dict] = []

    for inv in all_invoices:
        due_dt = _to_date(inv["due_date"])
        computed_days = (
            calculate_days_overdue(due_dt, reference_date=reference_date)
            if due_dt is not None
            else int(inv.get("days_overdue", 0))
        )
        if computed_days <= 0:
            continue

        if _is_within_cooldown(inv.get("last_reminded_at"), cooldown_days, reference_date=reference_date):
            continue

        if has_pending_draft(inv["invoice_id"], db_path=db_path):
            continue

        enriched = dict(inv)
        enriched["days_overdue"] = computed_days
        enriched["tone_level"] = determine_tone_level(computed_days)
        actionable.append(enriched)

    actionable.sort(key=lambda item: (-int(item["days_overdue"]), str(item["invoice_id"])))
    return actionable


def get_portfolio_summary(
    reference_date: Optional[Any] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> dict:
    """
    Compute exact portfolio totals across all stored invoices relative to `reference_date`.

    Returns:
        {
            "total_paid_amount": float,
            "total_overdue_amount": float,
            "total_upcoming_unpaid_amount": float,
            "overdue_count": int,
            "overdue_invoices": list[dict],
        }
    """
    init_db(db_path)
    invoices = get_all_invoices(status_filter=None, db_path=db_path)

    total_paid = 0.0
    total_overdue = 0.0
    total_upcoming_unpaid = 0.0
    overdue_invoices: list[dict] = []

    for inv in invoices:
        amount = float(inv["amount"])
        status = str(inv["status"]).strip()

        if status.lower() == "paid":
            total_paid += amount
            continue

        due_dt = _to_date(inv["due_date"])
        days_overdue = (
            calculate_days_overdue(due_dt, reference_date=reference_date)
            if due_dt is not None
            else int(inv.get("days_overdue", 0))
        )

        if days_overdue > 0:
            total_overdue += amount
            item = dict(inv)
            item["days_overdue"] = days_overdue
            item["tone_level"] = determine_tone_level(days_overdue)
            overdue_invoices.append(item)
        else:
            total_upcoming_unpaid += amount

    overdue_invoices.sort(key=lambda item: (-int(item["days_overdue"]), str(item["invoice_id"])))

    return {
        "total_paid_amount": round(total_paid, 2),
        "total_overdue_amount": round(total_overdue, 2),
        "total_upcoming_unpaid_amount": round(total_upcoming_unpaid, 2),
        "overdue_count": len(overdue_invoices),
        "overdue_invoices": overdue_invoices,
    }
