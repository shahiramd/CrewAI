from datetime import date
from pathlib import Path
import tempfile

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
    reject_draft,
    save_pending_draft,
)
from tools import (
    calculate_days_overdue,
    determine_tone_level,
    get_actionable_overdue_invoices,
    get_portfolio_summary,
    ingest_and_validate_file,
)


def run_tests() -> None:
    ref_date = date(2026, 12, 13)
    sample_csv = Path(__file__).resolve().parent / "sample_invoices.csv"
    assert sample_csv.exists(), "sample_invoices.csv must exist next to test_member1.py"

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_file = str(tmp_path / "test_receivables.db")

        try:
            init_db(db_file)
            result = ingest_and_validate_file(
                str(sample_csv),
                reference_date=ref_date,
                db_path=db_file,
            )
            assert result["valid_count"] == 5, f"Expected 5 valid rows, got {result}"
            assert result["invalid_count"] == 3, f"Expected 3 invalid rows, got {result}"
            assert len(result["errors"]) == 3

            quarantined = get_validation_errors(batch_id=result["batch_id"], db_path=db_file)
            assert len(quarantined) == 3

            assert calculate_days_overdue(date(2026, 12, 9), ref_date) == 4
            assert determine_tone_level(4) == "Polite"

            assert calculate_days_overdue(date(2026, 11, 29), ref_date) == 14
            assert determine_tone_level(14) == "Firm"

            assert calculate_days_overdue(date(2026, 11, 11), ref_date) == 32
            assert determine_tone_level(32) == "Urgent"

            all_invs = {inv["invoice_id"]: inv for inv in get_all_invoices(db_path=db_file)}
            assert abs(all_invs["INV-1002"]["amount"] - 128500.50) < 1e-6

            summary = get_portfolio_summary(reference_date=ref_date, db_path=db_file)
            assert summary["overdue_count"] == 3
            assert abs(summary["total_paid_amount"] - 64000.00) < 1e-6
            assert abs(summary["total_overdue_amount"] - 388500.50) < 1e-6
            assert abs(summary["total_upcoming_unpaid_amount"] - 32000.00) < 1e-6

            actionable = get_actionable_overdue_invoices(
                cooldown_days=7,
                reference_date=ref_date,
                db_path=db_file,
            )
            assert [inv["invoice_id"] for inv in actionable] == ["INV-1003", "INV-1002", "INV-1001"]

            draft_id_1 = save_pending_draft(
                {
                    "invoice_id": "INV-1001",
                    "tone_level": "Polite",
                    "subject": "Friendly reminder: INV-1001",
                    "draft_body": "Hi Kaveri Textiles, invoice INV-1001 is 4 days past due.",
                },
                db_path=db_file,
            )
            draft_id_1_dup = save_pending_draft(
                {
                    "invoice_id": "INV-1001",
                    "tone_level": "Polite",
                    "subject": "Duplicate attempt",
                    "draft_body": "Duplicate body",
                },
                db_path=db_file,
            )
            assert draft_id_1 == draft_id_1_dup
            assert has_pending_draft("INV-1001", db_path=db_file) is True
            assert len(get_pending_drafts(db_path=db_file)) == 1

            actionable_after_draft = get_actionable_overdue_invoices(
                cooldown_days=7,
                reference_date=ref_date,
                db_path=db_file,
            )
            assert "INV-1001" not in [inv["invoice_id"] for inv in actionable_after_draft]

            sent = mark_draft_sent(
                draft_id_1,
                final_subject="Final Subject: INV-1001",
                final_body="Final approved reminder body.",
                db_path=db_file,
            )
            assert sent is True
            assert has_pending_draft("INV-1001", db_path=db_file) is False

            actionable_after_send = get_actionable_overdue_invoices(
                cooldown_days=7,
                reference_date=ref_date,
                db_path=db_file,
            )
            assert "INV-1001" not in [inv["invoice_id"] for inv in actionable_after_send]

            actionable_after_cooldown = get_actionable_overdue_invoices(
                cooldown_days=7,
                reference_date=date(2026, 12, 21),
                db_path=db_file,
            )
            assert "INV-1001" in [inv["invoice_id"] for inv in actionable_after_cooldown]

            rej_draft_id = save_pending_draft(
                {
                    "invoice_id": "INV-1002",
                    "tone_level": "Firm",
                    "subject": "Firm reminder: INV-1002",
                    "draft_body": "Draft to reject.",
                },
                db_path=db_file,
            )
            assert reject_draft(rej_draft_id, reason="Tone too harsh", db_path=db_file) is True
            assert record_customer_response(
                draft_id_1,
                "Will clear payment by Friday.",
                db_path=db_file,
            ) is True

            pending_inv3_draft = save_pending_draft(
                {
                    "invoice_id": "INV-1003",
                    "tone_level": "Urgent",
                    "subject": "Urgent notice: INV-1003",
                    "draft_body": "Urgent payment notice.",
                },
                db_path=db_file,
            )
            assert has_pending_draft("INV-1003", db_path=db_file) is True
            assert mark_invoice_paid(
                "INV-1003",
                customer_response="NEFT UTR99887766 reconciled.",
                db_path=db_file,
            ) is True
            assert has_pending_draft("INV-1003", db_path=db_file) is False

            re_ingest = ingest_and_validate_file(
                str(sample_csv),
                reference_date=ref_date,
                db_path=db_file,
            )
            assert re_ingest["valid_count"] == 5
            post_reingest = {inv["invoice_id"]: inv for inv in get_all_invoices(db_path=db_file)}
            assert post_reingest["INV-1003"]["status"] == "Paid"
            assert post_reingest["INV-1003"]["days_overdue"] == 0
            assert post_reingest["INV-1001"]["last_reminded_at"] is not None

            audit_log = get_followup_audit_log(db_path=db_file)
            assert len(audit_log) == 3
            assert any(
                entry["id"] == pending_inv3_draft and entry["approval_status"] == "Rejected"
                for entry in audit_log
            )

            print("ALL ASSERTIONS PASSED SUCCESSFULLY!")
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                p = Path(db_file + suffix)
                if p.exists():
                    p.unlink()


if __name__ == "__main__":
    run_tests()