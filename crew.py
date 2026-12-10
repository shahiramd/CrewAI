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

DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "groq/openai/gpt-oss-120b")


def _load_member1_hooks(use_mock: bool = False):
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

    from database import init_db, save_pending_draft
    from tools import (
        get_actionable_overdue_invoices,
        has_pending_draft,
        ingest_and_validate_file,
    )

    def adapted_validate(file_path: str = "") -> dict[str, Any]:
        init_db()
        if not file_path:
            return {"status": "no_file_provided", "valid_count": 0, "invalid_count": 0}
        return ingest_and_validate_file(file_path=file_path)

    def adapted_overdue(cooldown_days: int = 7) -> list[dict[str, Any]]:
        init_db()
        rows = get_actionable_overdue_invoices(cooldown_days=int(cooldown_days))
        enriched: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            inv_id = str(item.get("invoice_id", "")).strip()
            already_pending = bool(inv_id and has_pending_draft(inv_id))
            item["has_existing_pending_draft"] = already_pending
            if already_pending:
                item["eligible_for_reminder"] = False
                item["skip_reason"] = "Already has a Pending reminder draft awaiting review."
            elif "eligible_for_reminder" not in item:
                item["eligible_for_reminder"] = True
            enriched.append(item)
        return enriched

    def adapted_save_draft(draft: dict[str, Any]) -> int:
        init_db()
        inv_id = str(draft["invoice_id"]).strip()
        if has_pending_draft(inv_id):
            return 0
        payload = {
            "invoice_id": inv_id,
            "draft_subject": draft["draft_subject"],
            "draft_body": draft["draft_body"],
            "tone": draft["tone"],
            "days_overdue": int(draft["days_overdue"]),
            "approval_status": "Pending",
        }
        return int(save_pending_draft(payload))

    return adapted_validate, adapted_overdue, adapted_save_draft


def _build_llm(provider: str = "groq", model: str | None = None) -> LLM:
    chosen_model = model or os.getenv("LLM_MODEL") or DEFAULT_GROQ_MODEL
    if provider.lower() == "groq":
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            raise EnvironmentError("GROQ_API_KEY is not set in environment or .env.")
        model_name = chosen_model if chosen_model.startswith("groq/") else f"groq/{chosen_model}"
        return LLM(model=model_name, api_key=api_key, temperature=0.2)

    return LLM(model=chosen_model, temperature=0.2)


def create_crew_tools(use_mock: bool = False, default_cooldown: int = 7):
    """Create CrewAI tool functions bound to validation, overdue-triage, and draft-save hooks."""
    validate_fn, overdue_fn, save_draft_fn = _load_member1_hooks(use_mock=use_mock)
    created_draft_ids: list[int] = []
    saved_by_invoice: dict[str, int] = {}

    @tool("Invoice Validation Summary Tool")
    def invoice_validation_summary_tool(file_path: str = "") -> str:
        """Return validation counts and details for valid and invalid invoice rows."""
        result = validate_fn(file_path)
        return json.dumps(result, indent=2)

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
            for row in get_actionable_overdue_invoices(cooldown_days=int(default_cooldown)):
                if str(row.get("invoice_id", "")).strip() == clean_id:
                    tone_val = str(row.get("tone_level") or row.get("tone") or "Polite").strip().capitalize()
                    days_val = int(row.get("days_overdue", 0))
                    break
        except Exception:
            pass

        if tone_val not in {"Polite", "Firm", "Urgent"}:
            tone_val = "Polite"

        clean_subject = " ".join(str(draft_subject).split())
        clean_body = str(draft_body).strip()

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


def run_receivables_crew(
    file_path: str = "",
    cooldown_days: int = 7,
    provider: str = "groq",
    model: str | None = None,
    use_mock: bool = False,
) -> dict[str, Any]:
    """
    Execute the 4-agent receivables follow-up pipeline sequentially.
    Returns structured status, draft counts, draft IDs, and final summary text.
    """
    try:
        llm = _build_llm(provider=provider, model=model)
        (
            validation_tool,
            overdue_tool,
            save_draft_tool,
            created_draft_ids,
        ) = create_crew_tools(use_mock=use_mock, default_cooldown=int(cooldown_days))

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

        source_desc = file_path if file_path else "existing database records"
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
            description="For each eligible invoice, call `save_pending_reminder_draft_tool` once with `invoice_id`, `draft_subject`, and `draft_body` (plain text with ID, amount, due date, payment info; no backticks). If none eligible, report 0 drafts. Summarize Pending drafts for review.",
            expected_output="Summary of Pending drafts saved.",
            agent=collections_copywriter,
            context=[t2, t3],
        )

        crew = Crew(
            agents=[validation_analyst, triage_specialist, ops_reporter, collections_copywriter],
            tasks=[t1, t2, t3, t4],
            process=Process.sequential,
            verbose=False,
        )

        result = crew.kickoff()
        final_text = getattr(result, "raw", None) or str(result)

        return {
            "status": "ok",
            "file_path": file_path,
            "cooldown_days": int(cooldown_days),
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
    parser.add_argument("--mock", dest="use_mock", action="store_true", help="Run with built-in mock hooks.")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    output = run_receivables_crew(
        file_path=args.file_path,
        cooldown_days=args.cooldown_days,
        provider=args.provider,
        model=args.model,
        use_mock=args.use_mock,
    )
    print(json.dumps(output, indent=2))
