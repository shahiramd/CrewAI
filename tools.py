from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any
import uuid

import pandas as pd

from database import (
    get_all_invoices,
    get_connection,
    init_db,
    log_validation_error,
    upsert_invoice,
)

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

COLUMN_ALIASES: dict[str, str] = {
    "invoice_id": "invoice_id",
    "invoice_no": "invoice_id",
    "invoice_number": "invoice_id",
    "inv_id": "invoice_id",
    "id": "invoice_id",
    "customer_name": "customer_name",
    "client": "customer_name",
    "client_name": "customer_name",
    "customer": "customer_name",
    "customer_email": "customer_email",
    "email": "customer_email",
    "client_email": "customer_email",
    "amount": "amount",
    "total": "amount",
    "balance": "amount",
    "invoice_amount": "amount",
    "due_date": "due_date",
    "due date": "due_date",
    "duedate": "due_date",
    "status": "status",
}

DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%m/%d/%Y",
)


def _resolve_reference_date(reference_date: date | datetime | str | None = None) -> date:
    if reference_date is None:
        return datetime.now(timezone.utc).date()
    if isinstance(reference_date, datetime):
        return reference_date.date()
    if isinstance(reference_date, date):
        return reference_date
    parsed = _parse_date(str(reference_date))
    if parsed is None:
        raise ValueError(f"Invalid reference_date: {reference_date!r}")
    return parsed


def _parse_date(value: Any) -> date | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip()
    if not text:
        return None

    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_amount(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if pd.isna(value):
            return None
        return float(value)

    cleaned = str(value).strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"[₹$€£,\s]", "", cleaned)
    try:
        return float(cleaned)
    except ValueError:
        return None


def calculate_days_overdue(
    due_date_obj: date | datetime | str,
    reference_date: date | datetime | str | None = None,
) -> int:
    due = (
        due_date_obj
        if isinstance(due_date_obj, date) and not isinstance(due_date_obj, datetime)
        else _parse_date(due_date_obj)
    )
    if due is None:
        raise ValueError(f"Unparseable due_date: {due_date_obj!r}")
    ref = _resolve_reference_date(reference_date)
    diff = (ref - due).days
    return diff if diff > 0 else 0


def determine_tone_level(days_overdue: int) -> str:
    if days_overdue <= 7:
        return "Polite"
    if days_overdue <= 21:
        return "Firm"
    return "Urgent"


def _normalize_column_name(col: Any) -> str:
    raw = str(col).strip().lower()
    collapsed = re.sub(r"\s+", " ", raw)
    if collapsed in COLUMN_ALIASES:
        return COLUMN_ALIASES[collapsed]
    underscored = collapsed.replace(" ", "_")
    return COLUMN_ALIASES.get(underscored, underscored)


def ingest_and_validate_file(
    file_path: str,
    reference_date: date | datetime | str | None = None,
    db_path: str = "receivables.db",
) -> dict[str, Any]:
    init_db(db_path)
    ref_date = _resolve_reference_date(reference_date)
    batch_id = f"batch-{uuid.uuid4().hex[:12]}"
    path = Path(file_path)

    if not path.exists():
        raise FileNotFoundError(f"Receivables file not found: {file_path}")

    suffix = path.suffix.lower()
    if suffix == ".csv":
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    elif suffix in (".xlsx", ".xls"):
        df = pd.read_excel(path, dtype=str, keep_default_na=False)
    else:
        raise ValueError(f"Unsupported file extension '{suffix}'. Expected .csv or .xlsx.")

    df.columns = [_normalize_column_name(c) for c in df.columns]

    seen_in_file: set[str] = set()
    valid_count = 0
    invalid_count = 0
    errors: list[dict[str, Any]] = []

    for idx, row in df.iterrows():
        row_number = int(idx) + 2
        raw_dict = {k: ("" if v is None else str(v).strip()) for k, v in row.items()}
        raw_json = json.dumps(raw_dict, ensure_ascii=False)

        reasons: list[str] = []

        invoice_id = raw_dict.get("invoice_id", "")
        customer_name = raw_dict.get("customer_name", "")
        customer_email = raw_dict.get("customer_email", "")
        raw_amount = raw_dict.get("amount", "")
        raw_due_date = raw_dict.get("due_date", "")
        raw_status = raw_dict.get("status", "")

        if not invoice_id:
            reasons.append("Missing required invoice_id")
        elif invoice_id in seen_in_file:
            reasons.append(f"Duplicate invoice_id '{invoice_id}' within same file")

        if not customer_name:
            reasons.append("Missing required customer_name")

        if not customer_email or not EMAIL_REGEX.match(customer_email):
            reasons.append(f"Invalid customer_email '{customer_email}'")

        parsed_amount = _parse_amount(raw_amount)
        if parsed_amount is None or parsed_amount <= 0:
            reasons.append(f"Invalid or non-positive amount '{raw_amount}'")

        parsed_due_date = _parse_date(raw_due_date)
        if parsed_due_date is None:
            reasons.append(
                f"Malformed due_date '{raw_due_date}' (expected YYYY-MM-DD, DD-MM-YYYY, DD/MM/YYYY, or MM/DD/YYYY)"
            )

        normalized_status = "Unpaid"
        if raw_status:
            status_lower = raw_status.lower()
            if status_lower in ("paid", "reconciled", "settled"):
                normalized_status = "Paid"
            elif status_lower in ("unpaid", "open", "overdue", "pending"):
                normalized_status = "Unpaid"
            else:
                reasons.append(f"Unsupported status '{raw_status}'")

        if reasons:
            invalid_count += 1
            reason_str = "; ".join(reasons)
            log_validation_error(
                batch_id=batch_id,
                row_number=row_number,
                raw_data=raw_json,
                error_reason=reason_str,
                db_path=db_path,
            )
            errors.append(
                {
                    "batch_id": batch_id,
                    "row_number": row_number,
                    "invoice_id": invoice_id,
                    "error_reason": reason_str,
                }
            )
            continue

        seen_in_file.add(invoice_id)
        assert parsed_due_date is not None
        assert parsed_amount is not None

        days_overdue = (
            0
            if normalized_status == "Paid"
            else calculate_days_overdue(parsed_due_date, reference_date=ref_date)
        )

        upsert_invoice(
            {
                "invoice_id": invoice_id,
                "customer_name": customer_name,
                "customer_email": customer_email,
                "amount": parsed_amount,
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
        "errors": errors,
    }


def _is_within_cooldown(
    last_reminded_at: str | None,
    cooldown_days: int,
    ref_date: date,
) -> bool:
    if not last_reminded_at:
        return False
    try:
        reminded_dt = datetime.fromisoformat(last_reminded_at.replace("Z", "+00:00"))
        reminded_date = reminded_dt.date()
    except ValueError:
        parsed = _parse_date(last_reminded_at[:10])
        if parsed is None:
            return False
        reminded_date = parsed

    cutoff = ref_date - timedelta(days=int(cooldown_days))
    return reminded_date > cutoff


def get_actionable_overdue_invoices(
    cooldown_days: int = 7,
    reference_date: date | datetime | str | None = None,
    db_path: str = "receivables.db",
) -> list[dict[str, Any]]:
    init_db(db_path)
    ref_date = _resolve_reference_date(reference_date)

    with get_connection(db_path) as conn:
        pending_rows = conn.execute(
            "SELECT DISTINCT invoice_id FROM followup_history WHERE approval_status = 'Pending';"
        ).fetchall()
        pending_invoice_ids = {str(r["invoice_id"]) for r in pending_rows}

        invoice_rows = conn.execute(
            """
            SELECT * FROM invoices
            WHERE LOWER(status) != 'paid';
            """
        ).fetchall()

    actionable: list[dict[str, Any]] = []
    for row in invoice_rows:
        inv = dict(row)
        computed_overdue = calculate_days_overdue(inv["due_date"], reference_date=ref_date)
        inv["days_overdue"] = computed_overdue

        if computed_overdue <= 0:
            continue
        if inv["invoice_id"] in pending_invoice_ids:
            continue
        if _is_within_cooldown(inv.get("last_reminded_at"), cooldown_days, ref_date):
            continue

        inv["suggested_tone"] = determine_tone_level(computed_overdue)
        actionable.append(inv)

    actionable.sort(key=lambda item: (-int(item["days_overdue"]), str(item["invoice_id"])))
    return actionable


def get_portfolio_summary(
    reference_date: date | datetime | str | None = None,
    db_path: str = "receivables.db",
) -> dict[str, Any]:
    init_db(db_path)
    ref_date = _resolve_reference_date(reference_date)
    all_invoices = get_all_invoices(db_path=db_path)

    total_paid_amount = 0.0
    total_overdue_amount = 0.0
    total_upcoming_unpaid_amount = 0.0
    overdue_invoices: list[dict[str, Any]] = []

    for inv in all_invoices:
        record = dict(inv)
        amount = float(record["amount"])
        status = str(record["status"])

        if status.lower() == "paid":
            record["days_overdue"] = 0
            total_paid_amount += amount
            continue

        days_overdue = calculate_days_overdue(record["due_date"], reference_date=ref_date)
        record["days_overdue"] = days_overdue

        if days_overdue > 0:
            record["suggested_tone"] = determine_tone_level(days_overdue)
            total_overdue_amount += amount
            overdue_invoices.append(record)
        else:
            total_upcoming_unpaid_amount += amount

    overdue_invoices.sort(key=lambda item: (-int(item["days_overdue"]), str(item["invoice_id"])))

    return {
        "total_paid_amount": round(total_paid_amount, 2),
        "total_overdue_amount": round(total_overdue_amount, 2),
        "total_upcoming_unpaid_amount": round(total_upcoming_unpaid_amount, 2),
        "overdue_count": len(overdue_invoices),
        "overdue_invoices": overdue_invoices,
    }