"""
Conflict Resolver tool — resolves disagreements between sources.

Milestone: M2 stub / M4 full implementation

Rule: the chosen value MUST equal one of the existing claims (never invented).
Every resolution is stored as a ConflictRecord and shown to the user.
"""

from __future__ import annotations
import os
from typing import List, Tuple
from datetime import datetime
from langchain_groq import ChatGroq
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

import config
from ..models import Task, ConflictRecord, DeadlineClaim


class ResolverChoice(BaseModel):
    chosen_value: str   # the chosen date as YYYY-MM-DD string
    reason: str


def _get_tool_llm() -> ChatGroq:
    api_key = config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
    return ChatGroq(
        model=config.TOOL_MODEL,
        temperature=0.0,
        max_tokens=512,
        groq_api_key=api_key or "mock_key",
    )


def _pick_by_heuristic(claims: List[DeadlineClaim]) -> Tuple[DeadlineClaim, str]:
    """Apply deterministic heuristics before falling back to LLM.

    Priority order:
    1. Most recent source_time wins (later announcement overrides earlier).
    2. Email beats automated LMS entry.
    3. None of the above → return None (LLM decides).
    """
    # Filter claims that have a known source_time
    timed = [c for c in claims if c.source_time is not None]
    if timed:
        best = max(timed, key=lambda c: c.source_time)
        return best, f"Latest source_time ({best.source_time.date().isoformat()}) from {best.source.kind}"

    # Email over LMS
    email_claims = [c for c in claims if c.source.kind == "email"]
    if email_claims:
        return email_claims[0], "Email source preferred over LMS (no timestamps available)"

    # Default to first claim
    return claims[0], "No heuristic applicable, using first claim"


def resolve_conflicts(
    tasks: List[Task],
    warnings: List[str],
) -> Tuple[List[Task], List[ConflictRecord]]:
    """Resolve conflicting deadline claims across tasks.

    For each task with more than one distinct deadline value:
    1. Try deterministic heuristics first.
    2. Ambiguous cases go to the LLM.
    3. Guard rule: chosen value MUST be one of the existing claims.

    Returns:
        (updated tasks with resolved deadlines, conflict records)
    """
    records: List[ConflictRecord] = []
    api_key = config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
    use_llm = bool(api_key)

    for task in tasks:
        # Only resolve if there are 2+ distinct deadline values
        distinct_values = list({str(cl.value) for cl in task.deadline_claims})
        if len(distinct_values) <= 1:
            continue

        claims = task.deadline_claims
        allowed_values = {str(cl.value) for cl in claims}

        # Step 1: Deterministic heuristics
        chosen_claim, reason = _pick_by_heuristic(claims)
        chosen_str = str(chosen_claim.value)

        if len({str(c.value) for c in claims if c.source_time is None}) > 1 and use_llm:
            # Step 2: LLM resolution for genuinely ambiguous cases
            claims_text = "\n".join(
                f"  - {cl.value} (source: {cl.source.kind}:{cl.source.id}, "
                f"time: {cl.source_time.isoformat() if cl.source_time else 'unknown'})"
                for cl in claims
            )
            prompt = (
                f"Two sources disagree on the deadline for task: '{task.title}'.\n\n"
                f"Claims:\n{claims_text}\n\n"
                "Pick the correct deadline and explain why.\n"
                "Rules:\n"
                "  - You MUST choose one of the values listed above. Do not invent a new date.\n"
                "  - A later source_time generally wins.\n"
                "  - A professor's email beats an automated LMS entry.\n"
                "  - If truly ambiguous, pick the later/safer date.\n\n"
                "Return chosen_value (YYYY-MM-DD) and reason."
            )
            llm = _get_tool_llm()
            structured_llm = llm.with_structured_output(ResolverChoice)
            try:
                choice: ResolverChoice = structured_llm.invoke([HumanMessage(content=prompt)])
                if choice.chosen_value in allowed_values:
                    chosen_str = choice.chosen_value
                    reason = choice.reason
                else:
                    # Guard rule violated — reject the LLM's invention
                    warnings.append(
                        f"Task '{task.title}': conflict resolver returned invalid value "
                        f"'{choice.chosen_value}' not in {allowed_values}. Using heuristic choice."
                    )
            except Exception as exc:
                warnings.append(
                    f"Task '{task.title}': conflict resolver LLM failed ({type(exc).__name__}), "
                    f"using heuristic choice."
                )

        # Apply the resolution
        from datetime import date
        try:
            resolved_date = date.fromisoformat(chosen_str)
            task.deadline = resolved_date
        except ValueError:
            warnings.append(f"Task '{task.title}': could not parse resolved date '{chosen_str}'")
            continue

        records.append(
            ConflictRecord(
                task_id=task.task_id,
                field="deadline",
                claims=claims,
                chosen=chosen_str,
                reason=reason,
            )
        )

    return tasks, records
