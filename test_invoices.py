"""
End-to-end verification suite for invoice ingestion, validation quarantine,
deterministic tone and cooldown rules, pending draft idempotency, and
payment reconciliation.
"""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

from database import (
    get_all_invoices,
    get_followup_audit_log,
    get_pending_drafts,
    get_validation_errors,
    has_pending_draft,
    init_db,
    mark_draft_sent,
    mark_invoice_paid,
    record_customer_response,
    save_pending_draft,
    upsert_invoice,
)
from tools import (
    calculate_days_overdue,
    determine_tone_level,
    get_actionable_overdue_invoices,
    get_portfolio_summary,
    ingest_and_validate_file,
)


def run_all_tests() -> None:
    ref_date = date(2026, 12, 8)
    sample_csv = Path(__file__).resolve().parent / "sample_invoices.csv"
    assert sample_csv.exists(), "sample_invoices.csv must exist beside test_invoices.py"

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_file = str(tmp_path / "test_receivables.db")

        init_db(db_file)
        ingest_result = ingest_and_validate_file(str(sample_csv), reference_date=ref_date, db_path=db_file)
        assert ingest_result["valid_count"] == 5, f"Expected 5 valid rows, got {ingest_result}"
        assert ingest_result["invalid_count"] == 3, f"Expected 3 invalid rows, got {ingest_result}"
        assert len(ingest_result["errors"]) == 3

        quarantined = get_validation_errors(batch_id=ingest_result["batch_id"], db_path=db_file)
        assert len(quarantined) == 3

        actionable_initial = get_actionable_overdue_invoices(
            cooldown_days=7, reference_date=ref_date, db_path=db_file
        )
        assert [inv["invoice_id"] for inv in actionable_initial] == ["INV-1003", "INV-1002", "INV-1001"]
        assert [inv["tone_level"] for inv in actionable_initial] == ["Urgent", "Firm", "Polite"]

        summary = get_portfolio_summary(reference_date=ref_date, db_path=db_file)
        assert summary["total_paid_amount"] == 15000.00
        assert summary["total_overdue_amount"] == round(12500.00 + 48500.50 + 1920.00, 2)
        assert summary["total_upcoming_unpaid_amount"] == 8400.00
        assert summary["overdue_count"] == 3

        draft_id_1 = save_pending_draft(
            {
                "invoice_id": "INV-1003",
                "tone_level": "Urgent",
                "subject": "Urgent Payment Reminder: INV-1003 (32 days overdue)",
                "draft_body": "Please settle INV-1003 immediately.",
            },
            db_path=db_file,
        )
        draft_id_2 = save_pending_draft(
            {
                "invoice_id": "INV-1003",
                "tone_level": "Urgent",
                "subject": "Duplicate attempt",
                "draft_body": "Should not create a second Pending row.",
            },
            db_path=db_file,
        )
        assert draft_id_1 == draft_id_2, "Pending draft creation must be idempotent per invoice_id"
        assert has_pending_draft("INV-1003", db_path=db_file) is True
        assert len(get_pending_drafts(db_path=db_file)) == 1

        actionable_after_draft = get_actionable_overdue_invoices(
            cooldown_days=7, reference_date=ref_date, db_path=db_file
        )
        assert [inv["invoice_id"] for inv in actionable_after_draft] == ["INV-1002", "INV-1001"]

        sent_ok = mark_draft_sent(
            draft_id=draft_id_1,
            final_subject="Final Urgent Notice: INV-1003",
            final_body="Approved by reviewer and sent.",
            db_path=db_file,
        )
        assert sent_ok is True
        assert has_pending_draft("INV-1003", db_path=db_file) is False

        actionable_after_send = get_actionable_overdue_invoices(
            cooldown_days=7, reference_date=ref_date, db_path=db_file
        )
        assert "INV-1003" not in [inv["invoice_id"] for inv in actionable_after_send]

        upsert_invoice(
            {
                "invoice_id": "INV-1005",
                "customer_name": "Vikram Desai",
                "customer_email": "vikram.desai@example.com",
                "amount": 15000.00,
                "due_date": "2026-11-15",
                "status": "Unpaid",
                "days_overdue": 23,
            },
            db_path=db_file,
        )
        paid_invoices = get_all_invoices(status_filter="Paid", db_path=db_file)
        assert any(inv["invoice_id"] == "INV-1005" for inv in paid_invoices)

        reconciled = mark_invoice_paid(
            "INV-1002",
            customer_response="UPI reference #998877 received.",
            db_path=db_file,
        )
        assert reconciled is True
        inv_1002_list = [i for i in get_all_invoices(db_path=db_file) if i["invoice_id"] == "INV-1002"]
        assert inv_1002_list[0]["status"] == "Paid"
        assert inv_1002_list[0]["days_overdue"] == 0

        assert record_customer_response(draft_id_1, "Client confirmed wire transfer.", db_path=db_file) is True
        audit_rows = get_followup_audit_log(db_path=db_file)
        assert len(audit_rows) == 1
        assert "wire transfer" in (audit_rows[0]["customer_response"] or "").lower()

        xlsx_path = tmp_path / "batch_test.xlsx"
        pd.DataFrame(
            [
                {
                    "invoice_no": "INV-2001",
                    "client": "Nandini Rao",
                    "email": "nandini.rao@example.com",
                    "total": "₹3,200.00",
                    "due date": "2026-11-29",
                }
            ]
        ).to_excel(xlsx_path, index=False, engine="openpyxl")

        xlsx_res = ingest_and_validate_file(str(xlsx_path), reference_date=ref_date, db_path=db_file)
        assert xlsx_res["valid_count"] == 1
        assert xlsx_res["invalid_count"] == 0
        assert calculate_days_overdue(date(2026, 11, 29), ref_date) == 9
        assert determine_tone_level(9) == "Firm"

    print("ALL ASSERTIONS PASSED SUCCESSFULLY.")


if __name__ == "__main__":
    run_all_tests()
