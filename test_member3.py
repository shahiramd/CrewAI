import os
from pathlib import Path
import smtplib
import tempfile

import database as db
import email_dispatch as ed


def expect_error(draft_id, path):
    try:
        ed.approve_and_send(draft_id, "s", "b", path)
    except ed.DispatchError:
        return
    raise AssertionError("expected DispatchError")


def make(path, invoice_id):
    db.upsert_invoice(
        dict(invoice_id=invoice_id, customer_name="C", customer_email="c@example.com",
             amount=10, due_date="2026-11-01", days_overdue=30), db_path=path)
    return db.save_pending_draft(
        dict(invoice_id=invoice_id, tone_level="Urgent", subject="s", draft_body="b"), db_path=path)


def run_tests():
    real_send = ed._smtp_send
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "t.db")
        db.init_db(path)
        sent = []
        ed._smtp_send = sent.append

        os.environ["DRY_RUN"] = "true"
        d = make(path, "A")
        ed.approve_and_send(d, "s", "b", path)
        assert not sent and not db.get_pending_drafts(path)

        os.environ["DRY_RUN"] = "false"
        d = make(path, "B")
        ed.approve_and_send(d, "Hello", "Edited body", path)
        assert len(sent) == 1 and sent[0]["To"] == "c@example.com"
        expect_error(d, path)  # no double send
        assert len(sent) == 1

        d = make(path, "C")
        def fail(_):
            raise smtplib.SMTPException("down")
        ed._smtp_send = fail
        expect_error(d, path)
        assert len(db.get_pending_drafts(path)) == 1  # failed send stays in queue

        ed._smtp_send = sent.append
        with db.get_connection(path) as conn:
            conn.execute("UPDATE invoices SET status='Paid' WHERE invoice_id='C'")
        expect_error(d, path)  # never chase a paid invoice
        assert len(sent) == 1
    ed._smtp_send = real_send
    print("ALL ASSERTIONS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_tests()
