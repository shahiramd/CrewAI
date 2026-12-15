"""
crew.py (Member 2 — CrewAI Orchestration & LLM Drafting Engine)
Runs a 4-agent sequential pipeline over Member 1's validation, overdue-triage,
and draft-persistence hooks, enforcing Human-in-the-Loop ('Pending') drafts.
"""

from __future__ import annotations

import argparse
import json
import os
import traceback
from pathlib import Path
from typing import Any

from crewai import Agent, Crew, LLM, Process, Task
from crewai.tools import tool
from pydantic import BaseModel, Field
from dotenv import load_dotenv

load_dotenv()

DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "groq/openai/gpt-oss-20b")


def resolve_db_path(db_path: str | None = None) -> str:
    """
    Pick the SQLite file. Defaults to the SAME file app.py uses, so drafts saved by the crew
    show up in the Streamlit 'Review & send' page: practice mode (DRY_RUN unset/true) ->
    demo.db, live mode (DRY_RUN=false) -> receivables.db. Override with --db or DB_PATH.
    """
    if db_path:
        return db_path
    if os.getenv("DB_PATH", "").strip():
        return os.getenv("DB_PATH").strip()
    return "receivables.db" if os.getenv("DRY_RUN", "true").strip().lower() == "false" else "demo.db"


def _load_member1_hooks(use_mock: bool = False, db_path: str = "receivables.db"):
    """
    Loads (run_file_validation_summary, get_eligible_overdue_invoices, save_reminder_draft).
    Uses local `tools.py` and `database.py` by default, or an in-memory mock if `use_mock=True`.
    """
    if use_mock:
        def mock_validate(file_path: str = "") -> dict[str, Any]:
            return {
                "source_file": file_path or "mock_invoices.csv",
                "valid_count": 3,
                "invalid_count": 1,
                "valid_invoice_ids": ["INV-101", "INV-102", "INV-103"],
                "invalid_rows": [{"row_number": 5, "validation_error": "Invalid email format"}],
            }

        def mock_overdue(cooldown_days: int = 7) -> list[dict[str, Any]]:
            return [
                {
                    "invoice_id": "INV-101",
                    "customer_name": "Kaveri Retail Pvt Ltd",
                    "customer_email": "accounts@kaveriretail.example.com",
                    "amount": 24500.0,
                    "currency": "INR",
                    "due_date": "2026-12-04",
                    "days_overdue": 6,
                    "tone": "Polite",
                    "eligible_for_reminder": True,
                    "skip_reason": None,
                },
                {
                    "invoice_id": "INV-102",
                    "customer_name": "Deccan Cloud Systems",
                    "customer_email": "billing@deccancloud.example.com",
                    "amount": 68000.0,
                    "currency": "INR",
                    "due_date": "2026-11-16",
                    "days_overdue": 24,
                    "tone": "Urgent",
                    "eligible_for_reminder": True,
                    "skip_reason": None,
                },
                {
                    "invoice_id": "INV-103",
                    "customer_name": "Malnad Foods",
                    "customer_email": "ap@malnadfoods.example.com",
                    "amount": 12000.0,
                    "currency": "INR",
                    "due_date": "2026-11-29",
                    "days_overdue": 11,
                    "tone": "Firm",
                    "eligible_for_reminder": False,
                    "skip_reason": f"Reminded within last {cooldown_days} days.",
                },
            ]

        mock_drafts: list[dict[str, Any]] = []

        def mock_save_draft(draft: dict[str, Any]) -> int:
            for idx, existing in enumerate(mock_drafts, start=1):
                if existing["invoice_id"] == draft["invoice_id"]:
                    return idx
            mock_drafts.append(dict(draft))
            return len(mock_drafts)

        return mock_validate, mock_overdue, mock_save_draft

    # has_pending_draft lives in database.py in every team version; tools.py may not re-export it.
    from database import has_pending_draft, init_db, save_pending_draft
    from tools import (
        get_actionable_overdue_invoices,
        ingest_and_validate_file,
    )

    def adapted_validate(file_path: str = "") -> dict[str, Any]:
        init_db(db_path)
        if not file_path:
            return {"status": "no_file_provided", "valid_count": 0, "invalid_count": 0}
        return ingest_and_validate_file(file_path=file_path, db_path=db_path)

    def adapted_overdue(cooldown_days: int = 7) -> list[dict[str, Any]]:
        init_db(db_path)
        rows = get_actionable_overdue_invoices(cooldown_days=int(cooldown_days), db_path=db_path)
        enriched: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            inv_id = str(item.get("invoice_id", "")).strip()
            already_pending = bool(inv_id and has_pending_draft(inv_id, db_path=db_path))
            item["has_existing_pending_draft"] = already_pending
            if already_pending:
                item["eligible_for_reminder"] = False
                item["skip_reason"] = "Already has a Pending reminder draft awaiting review."
            elif "eligible_for_reminder" not in item:
                item["eligible_for_reminder"] = True
            enriched.append(item)
        return enriched

    def adapted_save_draft(draft: dict[str, Any]) -> int:
        init_db(db_path)
        inv_id = str(draft["invoice_id"]).strip()
        if has_pending_draft(inv_id, db_path=db_path):
            return 0
        tone_val = str(draft.get("tone_level") or draft.get("tone") or "Follow-Up").strip()
        subj_val = str(draft.get("draft_subject") or draft.get("subject") or f"Payment Reminder: Invoice {inv_id}").strip()
        body_val = str(draft.get("draft_body") or draft.get("body") or "").strip()
        payload = {
            "invoice_id": inv_id,
            "customer_name": str(draft.get("customer_name") or "").strip(),
            "customer_email": str(draft.get("customer_email") or "").strip(),
            "subject": subj_val,
            "draft_subject": subj_val,
            "draft_body": body_val,
            "tone": tone_val,
            "tone_level": tone_val,
            "days_overdue": int(draft.get("days_overdue") or 0),
            "approval_status": "Pending",
        }
        return int(save_pending_draft(payload, db_path=db_path))

    return adapted_validate, adapted_overdue, adapted_save_draft


def _build_llm(provider: str = "groq", model: str | None = None) -> LLM:
    chosen_model = model or os.getenv("LLM_MODEL") or DEFAULT_GROQ_MODEL
    if provider.lower() == "groq":
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            raise EnvironmentError("GROQ_API_KEY is not set in environment or .env.")
        model_name = chosen_model if chosen_model.startswith("groq/") else f"groq/{chosen_model}"
        return LLM(max_retries=0, timeout=30, model=model_name, api_key=api_key, temperature=0.2)

    return LLM(model=chosen_model, temperature=0.2)


def create_crew_tools(
    use_mock: bool = False,
    default_cooldown: int = 7,
    preloaded_validation: dict[str, Any] | None = None,
    db_path: str = "receivables.db",
):
    """Create CrewAI tool functions bound to validation, overdue-triage, and draft-save hooks."""
    validate_fn, overdue_fn, save_draft_fn = _load_member1_hooks(use_mock=use_mock, db_path=db_path)
    created_draft_ids: list[int] = []
    saved_by_invoice: dict[str, int] = {}

    @tool("Invoice Validation Summary Tool")
    def invoice_validation_summary_tool(file_path: str = "") -> str:
        """Return validation counts and details for valid and invalid invoice rows."""
        # Ingestion already happened deterministically before the crew started; return that
        # summary instead of re-ingesting (avoids duplicate validation_errors rows).
        result = preloaded_validation if preloaded_validation is not None else validate_fn(file_path)
        return json.dumps(result, indent=2, default=str)

    @tool("Eligible Overdue Invoices Tool")
    def eligible_overdue_invoices_tool(cooldown_days: int = default_cooldown) -> str:
        """Fetch overdue unpaid invoices with precomputed days_overdue, tone, and eligibility."""
        rows = overdue_fn(cooldown_days=int(cooldown_days))
        return json.dumps(rows, indent=2)

    @tool("Save Pending Reminder Draft Tool")
    def save_pending_reminder_draft_tool(
        invoice_id: str,
        draft_subject: str,
        draft_body: str,
    ) -> str:
        """Save a reminder email draft as 'Pending' for human approval. Never sends emails."""
        clean_id = str(invoice_id).strip()
        if not clean_id:
            return json.dumps({"saved": False, "error": "Missing invoice_id"})

        if clean_id in saved_by_invoice:
            return json.dumps(
                {
                    "saved": False,
                    "duplicate_prevented": True,
                    "draft_id": saved_by_invoice[clean_id],
                    "invoice_id": clean_id,
                }
            )

        tone_val = "Polite"
        days_val = 0
        try:
            from tools import get_actionable_overdue_invoices
            for row in get_actionable_overdue_invoices(cooldown_days=int(default_cooldown), db_path=db_path):
                if str(row.get("invoice_id", "")).strip() == clean_id:
                    days_val = int(row.get("days_overdue", 0))
                    tone_val = _resolve_tone(row, days_val)
                    break
        except Exception:
            pass

        if tone_val not in {"Polite", "Firm", "Urgent"}:
            tone_val = "Polite"

        def _normalize_text(val: str) -> str:
            s = str(val).replace("\u202f", " ").replace("\u00a0", " ").replace("\u2013", "-")
            return s

        clean_subject = " ".join(_normalize_text(draft_subject).split())
        clean_body = _normalize_text(draft_body).strip()

        draft_id = int(
            save_draft_fn(
                {
                    "invoice_id": clean_id,
                    "draft_subject": clean_subject,
                    "draft_body": clean_body,
                    "tone": tone_val,
                    "days_overdue": days_val,
                    "approval_status": "Pending",
                }
            )
        )
        if draft_id <= 0:
            return json.dumps(
                {
                    "saved": False,
                    "duplicate_prevented": True,
                    "invoice_id": clean_id,
                    "reason": "Pending draft already exists.",
                }
            )
        saved_by_invoice[clean_id] = draft_id
        if draft_id not in created_draft_ids:
            created_draft_ids.append(draft_id)

        return json.dumps({"saved": True, "draft_id": draft_id, "invoice_id": clean_id})

    return (
        invoice_validation_summary_tool,
        eligible_overdue_invoices_tool,
        save_pending_reminder_draft_tool,
        created_draft_ids,
    )


def _resolve_tone(item: dict[str, Any], days_overdue: int) -> str:
    """Tone from whichever key the data layer provides; else derive it with the team's bands."""
    for key in ("tone_level", "suggested_tone", "tone"):
        val = str(item.get(key) or "").strip().capitalize()
        if val in {"Polite", "Firm", "Urgent"}:
            return val
    return "Polite" if days_overdue <= 7 else ("Firm" if days_overdue <= 21 else "Urgent")


def _fallback_email(inv_id: str, cust_name: str, tone: str, days_ov: int, amount: Any, due: str) -> tuple[str, str]:
    """Deterministic tone-calibrated email text (used when the LLM path is skipped or fails)."""
    try:
        amt = f"{float(amount):,.2f}"
    except (TypeError, ValueError):
        amt = str(amount)
    if tone == "Urgent":
        subject = f"URGENT: Invoice {inv_id} is {days_ov} days overdue"
        lead = (f"Invoice {inv_id} for {amt} (due {due}) is now {days_ov} days overdue "
                f"and requires your immediate attention.")
    elif tone == "Firm":
        subject = f"Payment Reminder: Invoice {inv_id} is overdue"
        lead = f"Invoice {inv_id} for {amt} was due on {due} and is now {days_ov} days overdue."
    else:
        subject = f"Friendly Reminder: Invoice {inv_id}"
        lead = f"This is a gentle reminder that invoice {inv_id} for {amt} was due on {due}."
    body = (
        f"Hello {cust_name},\n\n{lead}\n\n"
        "Please share a payment update or remit payment at your earliest convenience.\n\n"
        "Thank you,\nAccounts Receivable"
    )
    return subject, body


def run_receivables_crew(
    file_path: str = "",
    cooldown_days: int = 7,
    provider: str = "groq",
    model: str | None = None,
    use_mock: bool = False,
    use_llm: bool = True,
    db_path: str | None = None,
) -> dict[str, Any]:
    """
    Execute the receivables follow-up pipeline.

    Viva note: validation, overdue maths, cooldown and DB writes are deterministic Python.
    The LLM crew only adds wording/summaries, so if it is skipped (`use_llm=False` or env
    SKIP_CREW_LLM=1) or fails (rate limit, 'Tool choice is none'), a deterministic fallback
    still persists every eligible draft as 'Pending'. Nothing is ever auto-sent.
    """
    db_path = resolve_db_path(db_path)
    skip_llm = (not use_llm) or os.getenv("SKIP_CREW_LLM", "").strip() in {"1", "true", "True"}
    try:
        # Step 0 (deterministic, no LLM): validate + ingest the file so the invoices table is
        # current BEFORE any agent runs. This is why a Groq outage can never block drafting.
        ingest_fn, _, _ = _load_member1_hooks(use_mock=use_mock, db_path=db_path)
        validation_summary = ingest_fn(file_path)

        (
            validation_tool,
            overdue_tool,
            save_draft_tool,
            created_draft_ids,
        ) = create_crew_tools(
            use_mock=use_mock,
            default_cooldown=int(cooldown_days),
            preloaded_validation=validation_summary,
            db_path=db_path,
        )

        final_text = ""

        if skip_llm:
            final_text = f"LLM crew skipped (deterministic mode). Validation summary: {json.dumps(validation_summary, default=str)}"
        else:
            llm = _build_llm(provider=provider, model=model)

            validation_analyst = Agent(
                role="Validation Analyst",
                goal="Summarize valid/invalid invoice counts and reasons.",
                backstory="Report exact validation counts from tool output.",
                tools=[validation_tool],
                llm=llm,
                verbose=False,
                allow_delegation=False,
            )

            triage_specialist = Agent(
                role="Triage Specialist",
                goal=(
                    "Report eligible overdue invoices and skipped cooldown invoices using only "
                    "precomputed values from the eligible overdue invoices tool."
                ),
                backstory="Use deterministic tool fields; do not compute dates.",
                tools=[overdue_tool],
                llm=llm,
                verbose=False,
                allow_delegation=False,
            )

            ops_reporter = Agent(
                role="Operations Reporter",
                goal=(
                    "Produce a concise operations summary of eligible drafts to be queued for "
                    "human review and skipped invoices, never claiming emails are auto-sent."
                ),
                backstory="Keep summaries brief; focus on human draft review.",
                llm=llm,
                verbose=False,
                allow_delegation=False,
            )

            collections_copywriter = Agent(
                role="Collections Copywriter",
                goal=(
                    "Draft tailored reminder emails matching each eligible invoice's assigned tone "
                    "and save each one once as 'Pending' for human approval."
                ),
                backstory="Draft matching tone and save as Pending for review.",
                tools=[save_draft_tool],
                llm=llm,
                verbose=False,
                allow_delegation=False,
            )

            t1 = Task(
                description=f"Call `invoice_validation_summary_tool(file_path='{file_path}')`. Report valid/invalid counts and reasons.",
                expected_output="Brief validation summary.",
                agent=validation_analyst,
            )

            t2 = Task(
                description=f"Call `eligible_overdue_invoices_tool(cooldown_days={int(cooldown_days)})`. List eligible (id, customer, amount, currency, days_overdue, tone) and skipped (id, skip_reason).",
                expected_output="Eligible and skipped invoice list.",
                agent=triage_specialist,
                context=[t1],
            )

            t3 = Task(
                description="Short ops summary of counts, eligible items for human review, and skipped items. Never claim auto-sending.",
                expected_output="Short human-review summary.",
                agent=ops_reporter,
                context=[t1, t2],
            )

            t4 = Task(
                description=(
                    "Do NOT write drafts in text without saving them. For EVERY eligible invoice from triage, "
                    "you MUST invoke the tool `save_pending_reminder_draft_tool` once with `invoice_id`, "
                    "`draft_subject`, and `draft_body` (plain text with ID, amount, due date, and payment "
                    "instructions; no markdown backticks). Only after calling `save_pending_reminder_draft_tool` "
                    "for each eligible invoice (or if zero are eligible), write a brief summary of the Pending "
                    "drafts saved for human review."
                ),
                expected_output="Confirmation after invoking save_pending_reminder_draft_tool for each eligible invoice.",
                agent=collections_copywriter,
                context=[t2, t3],
            )

            crew = Crew(
                agents=[validation_analyst, triage_specialist, ops_reporter, collections_copywriter],
                tasks=[t1, t2, t3, t4],
                process=Process.sequential,
                verbose=False,
            )

            try:
                result = crew.kickoff()
                final_text = getattr(result, "raw", None) or str(result)
            except Exception as kick_exc:
                final_text = f"Crew kickoff fallback triggered due to: {kick_exc}"

        # Safety net: persist anything the agents did not save. `fallback_overdue_fn` already
        # excludes invoices that have a Pending draft, so this never creates duplicates.
        seen_invoices: set[str] = set()
        _, fallback_overdue_fn, fallback_save_fn = _load_member1_hooks(use_mock=use_mock, db_path=db_path)
        eligible_items = fallback_overdue_fn(int(cooldown_days)) or []
        for item in eligible_items:
            if not isinstance(item, dict) or not item.get("eligible_for_reminder", True):
                continue
            inv_id = str(item.get("invoice_id") or "").strip()
            if not inv_id or inv_id in seen_invoices:
                continue
            days_ov = int(item.get("days_overdue") or 0)
            tone = _resolve_tone(item, days_ov)
            subject, body = _fallback_email(
                inv_id,
                str(item.get("customer_name") or "Customer").strip(),
                tone,
                days_ov,
                item.get("amount"),
                str(item.get("due_date") or ""),
            )
            saved_id = fallback_save_fn(
                {
                    "invoice_id": inv_id,
                    "customer_name": item.get("customer_name", ""),
                    "customer_email": item.get("customer_email", ""),
                    "days_overdue": days_ov,
                    "tone_level": tone,
                    "subject": subject,
                    "draft_body": body,
                }
            )
            seen_invoices.add(inv_id)
            if saved_id and int(saved_id) > 0 and int(saved_id) not in created_draft_ids:
                created_draft_ids.append(int(saved_id))

        return {
            "status": "ok",
            "file_path": file_path,
            "cooldown_days": int(cooldown_days),
            "llm_used": not skip_llm,
            "db_path": db_path,
            "drafts_created": len(created_draft_ids),
            "draft_ids": created_draft_ids,
            "final_agent_output": final_text,
        }

    except Exception as exc:
        return {
            "status": "error",
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "traceback": traceback.format_exc(),
            "drafts_created": 0,
            "draft_ids": [],
            "final_agent_output": "",
        }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Member 2 Receivables Follow-up Crew.")
    parser.add_argument("--file", dest="file_path", default="", help="Path to CSV/XLSX invoice file.")
    parser.add_argument("--cooldown", dest="cooldown_days", type=int, default=7, help="Cooldown window in days.")
    parser.add_argument("--provider", dest="provider", default="groq", help="LLM provider (default: groq).")
    parser.add_argument("--model", dest="model", default=None, help="Optional model override.")
    parser.add_argument("--mock", dest="use_mock", action="store_true", help="Run with built-in mock hooks (in-memory, writes NOTHING to receivables.db).")
    parser.add_argument("--db", dest="db_path", default=None, help="SQLite file (default: same one app.py uses: demo.db in practice mode, receivables.db when DRY_RUN=false).")
    parser.add_argument("--no-llm", dest="no_llm", action="store_true", help="Skip CrewAI/Groq; deterministic run that still saves Pending drafts.")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    output = run_receivables_crew(
        file_path=args.file_path,
        cooldown_days=args.cooldown_days,
        provider=args.provider,
        model=args.model,
        use_mock=args.use_mock,
        use_llm=not args.no_llm,
        db_path=args.db_path,
    )
    print(json.dumps(output, indent=2))