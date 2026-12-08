"""
CrewAI agent orchestration for drafting overdue invoice follow-ups.

Architectural Note (Viva Defense):
- Deterministic Python functions (`get_actionable_overdue_invoices`, `determine_tone_level`,
  `save_pending_draft`, `has_pending_draft`) control eligibility, cooldown windows,
  tone escalation, and idempotent draft persistence.
- The LLM (Gemini or Groq via environment configuration) only drafts clear, context-aware
  email copy for human-in-the-loop review (`approval_status='Pending'`)—it never mutates
  payment status or bypasses cooldown rules on its own.
"""

from __future__ import annotations

import os
from typing import Optional

from crewai import Agent, Crew, LLM, Process, Task
from crewai.tools import tool

from database import DEFAULT_DB_PATH, get_pending_drafts, has_pending_draft, save_pending_draft
from tools import determine_tone_level, get_actionable_overdue_invoices


def _build_llm() -> LLM:
    """
    Initialize a CrewAI `LLM` using Groq if `GROQ_API_KEY` is set, otherwise Gemini
    via `GEMINI_API_KEY` / `GOOGLE_API_KEY`.
    """
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        model_name = os.getenv("GROQ_MODEL", "groq/llama-3.3-70b-versatile").strip()
        return LLM(model=model_name, api_key=groq_key, temperature=0.2)

    gemini_key = (
        os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip()
    )
    if gemini_key:
        model_name = os.getenv("GEMINI_MODEL", "gemini/gemini-2.5-flash").strip()
        return LLM(model=model_name, api_key=gemini_key, temperature=0.2)

    raise RuntimeError(
        "Set GROQ_API_KEY or GEMINI_API_KEY (or GOOGLE_API_KEY) in your environment or .env file."
    )


@tool("Fetch Actionable Overdue Invoices")
def fetch_overdue_invoices_tool(cooldown_days: int = 7) -> list[dict]:
    """Return unpaid overdue invoices eligible for follow-up outside the cooldown window."""
    return get_actionable_overdue_invoices(cooldown_days=cooldown_days)


@tool("Persist Pending Follow-Up Draft")
def persist_pending_draft_tool(
    invoice_id: str,
    tone_level: str,
    subject: str,
    draft_body: str,
) -> dict:
    """Save a generated email draft strictly with status 'Pending' for human approval."""
    if has_pending_draft(invoice_id):
        return {"status": "skipped_existing_pending", "invoice_id": invoice_id}

    draft_id = save_pending_draft(
        {
            "invoice_id": invoice_id,
            "tone_level": tone_level,
            "subject": subject,
            "draft_body": draft_body,
        }
    )
    return {"status": "saved_pending", "invoice_id": invoice_id, "draft_id": draft_id}


def generate_followup_drafts(
    cooldown_days: int = 7,
    reference_date: Optional[str] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> list[dict]:
    """
    Run the follow-up drafting crew for eligible overdue invoices and return all
    currently pending drafts ready for human approval in the UI.
    """
    eligible = get_actionable_overdue_invoices(
        cooldown_days=cooldown_days,
        reference_date=reference_date,
        db_path=db_path,
    )
    if not eligible:
        return get_pending_drafts(db_path=db_path)

    llm = _build_llm()

    collector_agent = Agent(
        role="Receivables Follow-Up Specialist",
        goal=(
            "Draft clear, accurate, and tone-matched payment reminder emails for overdue "
            "invoices without fabricating amounts, dates, or payment commitments."
        ),
        backstory=(
            "You assist an accounts receivable team by turning verified overdue invoice records "
            "into concise email drafts that a human reviewer approves before sending."
        ),
        tools=[fetch_overdue_invoices_tool, persist_pending_draft_tool],
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )

    invoice_lines = "\n".join(
        (
            f"- invoice_id={inv['invoice_id']}, customer={inv['customer_name']} "
            f"<{inv['customer_email']}>, amount={inv['amount']}, due_date={inv['due_date']}, "
            f"days_overdue={inv['days_overdue']}, tone_level={determine_tone_level(inv['days_overdue'])}"
        )
        for inv in eligible
    )

    draft_task = Task(
        description=(
            "For each overdue invoice listed below, call `Persist Pending Follow-Up Draft` "
            "once with a clear subject line and body matching its exact `tone_level` "
            "('Polite' for 1-7 days, 'Firm' for 8-21 days, 'Urgent' for 22+ days):\n"
            f"{invoice_lines}\n\n"
            "Include the invoice ID, amount, and due date accurately in every draft."
        ),
        expected_output="Confirmation that pending drafts have been saved for each eligible invoice.",
        agent=collector_agent,
    )

    crew = Crew(
        agents=[collector_agent],
        tasks=[draft_task],
        process=Process.sequential,
        verbose=False,
    )
    crew.kickoff()

    # Deterministic fallback guarantee: if the model skipped saving any eligible invoice,
    # persist a clean structured pending draft so the HITL queue stays consistent.
    for inv in eligible:
        tone = determine_tone_level(inv["days_overdue"])
        if not has_pending_draft(inv["invoice_id"], db_path=db_path):
            save_pending_draft(
                {
                    "invoice_id": inv["invoice_id"],
                    "customer_name": inv["customer_name"],
                    "customer_email": inv["customer_email"],
                    "days_overdue": inv["days_overdue"],
                    "tone_level": tone,
                    "subject": f"{tone} Payment Reminder: Invoice {inv['invoice_id']} ({inv['days_overdue']} days overdue)",
                    "draft_body": (
                        f"Hello {inv['customer_name']},\n\n"
                        f"This is a {tone.lower()} reminder that invoice {inv['invoice_id']} "
                        f"for {inv['amount']} (due {inv['due_date']}) is currently "
                        f"{inv['days_overdue']} days overdue.\n\n"
                        f"Please share payment confirmation or let us know if any reconciliation "
                        f"details are needed.\n\nBest regards,\nAccounts Receivable Team"
                    ),
                },
                db_path=db_path,
            )

    return get_pending_drafts(db_path=db_path)
