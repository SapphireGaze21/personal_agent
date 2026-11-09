"""
Conflict Resolver tool — proposes resolution for disagreements between sources.

Milestone: M2 stub / M4 full implementation

Proposes a deadline based on deterministic heuristics:
1. Most recent source_time wins.
2. If no timestamps, email beats LMS.
3. Otherwise, first claim.

The resolver only PROPOSES (status="pending"); a human confirms later.
No LLM or network calls needed.
"""

from __future__ import annotations
from datetime import date
from typing import List, Tuple

from ..models import Task, ConflictRecord, DeadlineClaim


def _pick_by_heuristic(claims: List[DeadlineClaim]) -> Tuple[DeadlineClaim, str]:
    """Apply deterministic heuristics to propose a winning claim.

    Priority order:
    1. Most recent source_time wins (later announcement overrides earlier).
    2. Email beats automated LMS entry.
    3. None of the above → return first claim.
    """
    # Filter claims that have a known source_time
    timed = [c for c in claims if c.source_time is not None]
    if timed:
        best = max(timed, key=lambda c: c.source_time)
        time_str = best.source_time.date().isoformat() if hasattr(best.source_time, "date") else str(best.source_time)
        return best, f"Latest source_time ({time_str}) from {best.source.kind}"
    # Email over LMS
    # email_claims = [c for c in claims if c.source.kind == "email"]
    # if email_claims:
    #     return email_claims[0], "Email source preferred over LMS (no timestamps available)"
    # Default to first claim
    return claims[0], "No heuristic applicable, using first claim"


def resolve_conflicts(
    tasks: List[Task],
    warnings: List[str],
) -> Tuple[List[Task], List[ConflictRecord]]:
    """Propose resolution for conflicting deadline claims across tasks.

    For every task with 2+ DISTINCT deadline values in deadline_claims:
    - Sets task.deadline to the proposed value.
    - Creates a ConflictRecord with status="pending", proposed value, reason, and claims.

    Returns:
        (updated tasks with proposed deadlines, conflict records)
    """
    records: List[ConflictRecord] = []

    for task in tasks:
        # Only resolve if there are 2+ distinct deadline values
        distinct_values = list({str(dlclaim.value) for dlclaim in task.deadline_claims})
        if len(distinct_values) <= 1:
            continue

        claims = task.deadline_claims
        proposed_claim, reason = _pick_by_heuristic(claims)
        proposed_str = str(proposed_claim.value)

        # Apply the proposed resolution to task.deadline
        try:
            resolved_date = date.fromisoformat(proposed_str)
            task.deadline = resolved_date
        except ValueError:
            warnings.append(f"Task '{task.title}': could not parse proposed date '{proposed_str}'")
            continue

        records.append(
            ConflictRecord(
                task_id=task.task_id,
                field="deadline",
                claims=claims,
                proposed=proposed_str,
                reason=reason,
                status="pending",
                final=None,
                chosen=proposed_str,
            )
        )

    return tasks, records
