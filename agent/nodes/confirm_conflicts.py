"""
Confirm Conflicts node — human-in-the-loop confirmation of proposed deadline resolutions.

Milestone: M2 / M4

Reads pending ConflictRecords from state. For each pending conflict:
- If config.CONFIRM_CONFLICTS is False:
    Auto-accepts the proposal, sets record.status="auto_accepted", record.final=proposed,
    and appends a warning.
- Otherwise:
    Presents task title, course, all claims, proposed date, and reason to the human.
    Uses LangGraph interrupt() to ask the human to accept or override.
    The chosen date MUST equal one of the claim values. If not, keeps proposed date
    and appends a warning.
    Updates task.deadline, sets record.final, and updates record.status
    ("confirmed" if accepted, "overridden" if the human picked another claim).
"""

from __future__ import annotations
from copy import deepcopy
from datetime import date
from typing import Dict, Any, List

from langgraph.types import interrupt

import config
from ..models import ConflictRecord, Task
from ..trace import emit_event, traced_node


@traced_node("confirm_conflicts")
def confirm_conflicts(state: dict) -> dict:
    """LangGraph node: confirms pending deadline conflicts with human input.

    Input: state containing 'conflicts', 'tasks', and 'warnings'.
    Output: state with updated tasks, conflicts, and warnings.
    """
    conflicts = deepcopy(state.get("conflicts", []))
    if not conflicts:
        return {}  # FIX 2: nothing changed → empty partial update (not the whole state)

    # Identify pending records
    pending_records = [
        c for c in conflicts
        if (c.status if hasattr(c, "status") else c.get("status")) == "pending"
    ]
    if not pending_records:
        return {}  # FIX 2: nothing changed

    tasks = deepcopy(state.get("tasks", []))
    task_map: Dict[str, Any] = {}
    for t in tasks:
        tid = t.task_id if hasattr(t, "task_id") else t.get("task_id")
        if tid:
            task_map[tid] = t

    # FIX 2: start EMPTY — only new warnings are returned (reducer appends them).
    warnings: List[str] = []

    # If CONFIRM_CONFLICTS is False, auto-accept proposals (for test/ablation)
    if not config.CONFIRM_CONFLICTS:
        for rec in pending_records:
            tid = rec.task_id if hasattr(rec, "task_id") else rec.get("task_id")
            proposed = rec.proposed if hasattr(rec, "proposed") else rec.get("proposed")
            task = task_map.get(tid)
            task_title = (task.title if hasattr(task, "title") else task.get("title")) if task else tid

            if hasattr(rec, "status"):
                rec.status = "auto_accepted"
                rec.final = proposed
                rec.chosen = proposed
            else:
                rec["status"] = "auto_accepted"
                rec["final"] = proposed
                rec["chosen"] = proposed

            if task:
                d_obj = date.fromisoformat(proposed)
                if hasattr(task, "deadline"):
                    task.deadline = d_obj
                else:
                    task["deadline"] = d_obj

            emit_event("conflict_resolution", "confirm_conflicts", "Auto-accept proposed deadline", {
                "task_id": tid, "proposed": proposed, "final": proposed, "outcome": "auto_accepted",
            })
            warnings.append(
                f"Conflict for task '{task_title}': auto-accepted proposed deadline '{proposed}' (CONFIRM_CONFLICTS=False)"
            )

        # FIX 2: partial update — updated tasks/conflicts + only the new warnings
        return _confirmed_updates(state, tasks, conflicts, warnings)

    # Emit final decisions after all responses so interrupt replay cannot duplicate them.
    decisions = []
    for rec in pending_records:
        tid = rec.task_id if hasattr(rec, "task_id") else rec.get("task_id")
        proposed = rec.proposed if hasattr(rec, "proposed") else rec.get("proposed")
        reason = rec.reason if hasattr(rec, "reason") else rec.get("reason")
        claims = rec.claims if hasattr(rec, "claims") else rec.get("claims", [])
        task = task_map.get(tid)
        task_title = (task.title if hasattr(task, "title") else task.get("title")) if task else tid
        task_course = (task.course if hasattr(task, "course") else task.get("course")) if task else ""

        # Format claims info and collect valid claim dates
        claims_info = []
        valid_dates = set()
        for c in claims:
            c_val = str(c.value if hasattr(c, "value") else c.get("value"))
            valid_dates.add(c_val)
            c_src = c.source if hasattr(c, "source") else c.get("source")
            src_kind = c_src.kind if hasattr(c_src, "kind") else (c_src.get("kind") if isinstance(c_src, dict) else "unknown")
            src_id = c_src.id if hasattr(c_src, "id") else (c_src.get("id") if isinstance(c_src, dict) else "unknown")
            src_time = c.source_time if hasattr(c, "source_time") else c.get("source_time")
            time_str = src_time.isoformat() if src_time else "none"
            claims_info.append(f"  - {c_val} (source: {src_kind}:{src_id}, time: {time_str})")

        claims_text = "\n".join(claims_info)
        question_text = (
            f"Conflict for task: '{task_title}' (Course: {task_course or 'N/A'})\n"
            f"Claims:\n{claims_text}\n"
            f"Proposed date: {proposed} (Reason: {reason})\n"
            f"Accept proposed date, or pick another claim from {sorted(list(valid_dates))}?"
        )

        human_prompt = {
            "task_id": tid,
            "task_title": task_title,
            "course": task_course,
            "claims": claims_info,
            "proposed": proposed,
            "reason": reason,
            "valid_dates": sorted(list(valid_dates)),
            "question": question_text,
        }

        # Interrupt execution to wait for human input
        human_input = interrupt(human_prompt)

        # Parse response
        if isinstance(human_input, dict):
            resp_str = str(human_input.get("choice", human_input.get("date", human_input.get("action", "")))).strip()
        else:
            resp_str = str(human_input).strip()

        # Check choice
        is_accept = resp_str.lower() in ("accept", "yes", "y", "confirm", "confirmed", "ok") or resp_str == proposed

        if is_accept:
            final_date = proposed
            new_status = "confirmed"
        elif resp_str in valid_dates:
            final_date = resp_str
            new_status = "overridden"
        else:
            # Must equal one of claim values; if not, keep proposed and append warning
            final_date = proposed
            new_status = "confirmed"
            warnings.append(
                f"Conflict for task '{task_title}': Chosen date '{resp_str}' does not match any claim {sorted(list(valid_dates))}. "
                f"Kept proposed date '{proposed}'."
            )

        # Update record
        if hasattr(rec, "status"):
            rec.status = new_status
            rec.final = final_date
            rec.chosen = final_date
        else:
            rec["status"] = new_status
            rec["final"] = final_date
            rec["chosen"] = final_date

        # Update task deadline
        if task:
            d_obj = date.fromisoformat(final_date)
            if hasattr(task, "deadline"):
                task.deadline = d_obj
            else:
                task["deadline"] = d_obj

        decisions.append({
            "task_id": tid, "proposed": proposed, "final": final_date,
            "outcome": new_status if is_accept or resp_str in valid_dates else "invalid_choice",
        })

    for decision in decisions:
        emit_event("conflict_resolution", "confirm_conflicts", "Finalize deadline", decision)

    # FIX 2: partial update — updated tasks/conflicts + only the new warnings
    return _confirmed_updates(state, tasks, conflicts, warnings)



def _confirmed_updates(state, tasks, conflicts, warnings):
    updates = {"tasks": tasks, "conflicts": conflicts, "warnings": warnings}
    if "extracted_tasks" in state:
        deadlines = {}
        for record in conflicts:
            task_id = record.task_id if hasattr(record, "task_id") else record.get("task_id")
            final = record.final if hasattr(record, "final") else record.get("final")
            if final:
                deadlines[task_id] = final
        updates["extracted_tasks"] = [
            {**task, "deadline": deadlines.get(task.get("task_id"), task.get("deadline"))}
            for task in state["extracted_tasks"]
        ]
    return updates
