"""Build a calendar-constrained plan, using the model when available."""

from collections import defaultdict
from datetime import timedelta
import json
import os
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

import config
from agent.calendar.free_slots import free_slots
from agent.calendar.planning import effort_seconds, fixed_blocks, greedy_plan, planning_time
from agent.calendar.preferences import load_preferences
from agent.llm import traced_llm_call
from agent.models import ContextManifest, PlanProposal
from agent.state import AgentState
from agent.trace import emit_event, fingerprint, traced_node


def _available_slots(state, tasks, current, preferences):
    # An unavailable calendar gives us no way to verify that a time is free.
    if not tasks or state.get("source_status", {}).get("calendar") == "unavailable":
        return []
    start = current.date()
    end = start + timedelta(days=config.PLANNING_HORIZON_DAYS)
    # Keep the full horizon if any task has no deadline. Otherwise, stop at the last deadline.
    if all(task.deadline is not None for task in tasks):
        end = min(end, max(task.deadline for task in tasks))
    # During a replan, only the affected dates can receive new blocks.
    affected = set(state.get("affected_dates", [])) if state.get("planner_mode") == "replan" else None
    # The calendar helper subtracts busy events. Here we drop elapsed slots and days off.
    return [
        slot for slot in free_slots({**state, "planning_preferences": preferences}, start, end)
        if (slot.date > start or slot.start >= current.time())
        and ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[slot.date.weekday()] not in preferences.no_study_days
        and (affected is None or slot.date in affected)
    ]


def _model_plan(tasks, slots, preferences, fixed, feedback):
    prompt = (Path(__file__).parents[1] / "prompts" / "planner.txt").read_text(encoding="utf-8")
    # Group free slots by date so the model can match each proposed block to a window.
    by_day = defaultdict(list)
    for slot in slots:
        by_day[slot.date.isoformat()].append([slot.start.isoformat(), slot.end.isoformat()])
    # Send task summaries, scheduling limits, locked blocks, and any prior validation errors.
    payload = {
        "tasks": [{
            "task_id": task.task_id, "title": task.title, "course": task.course,
            "deadline": task.deadline.isoformat() if task.deadline else None,
            "effort_hours": effort_seconds(task) / 3600, "grade_weight": task.grade_weight,
            "trust": task.trust,
        } for task in tasks],
        "free_slots": by_day, "max_study_hours_per_day": preferences.max_study_hours_per_day,
        "fixed_blocks": [block.model_dump(mode="json", exclude={"reason"}) for block in fixed],
        "validation_feedback": [issue.model_dump(mode="json") for issue in feedback],
    }
    # PlanProposal checks the response shape. The validator checks whether the blocks really fit.
    return traced_llm_call(
        "planner", "planner",
        [SystemMessage(content=prompt), HumanMessage(content=json.dumps(payload))],
        PlanProposal, ContextManifest(
            tasks=[task.task_id for task in tasks], calendar_dates=sorted({slot.date for slot in slots}),
            untrusted_ids=[task.task_id for task in tasks if task.trust == "low"],
        ),
    )


@traced_node("planner")
def planner(state: AgentState) -> dict:
    # Reuse the planning time and preferences already recorded in this run when available.
    current = planning_time(state)
    preferences = state.get("planning_preferences") or load_preferences()
    tasks = state.get("tasks", [])
    # A partial replan carries forward blocks on dates outside the requested change.
    fixed = fixed_blocks(state)
    fixed_ids = {block.task_id for block in fixed}
    # Date-only deadlines begin at midnight. Tasks due today are already overdue here.
    # Keep tasks with locked blocks so those blocks still count toward their effort.
    overdue = [task.task_id for task in tasks
               if task.deadline is not None and task.deadline <= current.date() and task.task_id not in fixed_ids]
    eligible = [task for task in tasks if task.task_id not in overdue]
    # Only tasks with a source reference can be scheduled.
    model_tasks = [task for task in eligible if task.sources]
    # A retry uses the same slots so the model can fix its proposal against the same calendar.
    slots = state.get("free_slots", []) if state.get("retry_count") else _available_slots(
        state, model_tasks, current, preferences,
    )
    # Compute a deterministic plan first. It supplies the fallback and gives the validator
    # an independent check on which tasks might genuinely be short on time.
    baseline = greedy_plan(eligible, slots, preferences.max_study_hours_per_day, fixed)
    attempt = state.get("retry_count", 0) + 1
    attempt_limit = max(1, config.MAX_PLAN_RETRIES)
    source = "greedy"
    proposal = baseline
    fallback_reason = None

    # Keep the greedy result when there is nothing to schedule, or the model cannot run.
    if slots and model_tasks and preferences.max_study_hours_per_day > 0:
        if attempt > attempt_limit:
            fallback_reason = "validation_retries_exhausted"
        elif not (config.GROQ_API_KEY or os.getenv("GROQ_API_KEY")):
            fallback_reason = "missing_api_key"
        else:
            # Only hard issues trigger a retry. Send those issues back as structured feedback.
            validation = state.get("validation")
            feedback = [issue for issue in validation.issues if issue.severity == "hard"] if validation else []
            if feedback:
                emit_event("retry", "planner", "Retry with validation feedback", {
                    "attempt": attempt, "max_attempts": attempt_limit,
                    "issue_codes": [issue.code for issue in feedback],
                })
            try:
                draft = _model_plan(model_tasks, slots, preferences, fixed, feedback)
                # The model proposes new blocks. Python restores the locked blocks and
                # keeps unsourced tasks in the unscheduled list so they remain visible.
                proposal = PlanProposal(
                    blocks=sorted(fixed + draft.blocks, key=lambda block: (block.date, block.start.isoformat())),
                    left_out=sorted(set(draft.left_out) | {task.task_id for task in eligible if not task.sources}),
                )
                source = "llm"
            except Exception as exc:
                emit_event("fallback", "planner", "Use greedy scheduling after model failure", {
                    "reason": type(exc).__name__, "attempt": attempt, "max_attempts": attempt_limit,
                }, status="fallback")

    if fallback_reason:
        emit_event("fallback", "planner", "Use greedy scheduling", {
            "reason": fallback_reason, "attempt": attempt, "max_attempts": attempt_limit,
        }, status="fallback")
    # Record how each proposed block maps back to its original task sources.
    task_sources = {task.task_id: task.sources for task in tasks}
    emit_event("plan_proposed", "planner", "Propose study schedule", {
        "mode": state.get("planner_mode", "full"), "source": source, "attempt": attempt,
        "block_count": len(proposal.blocks), "blocks_hash": fingerprint(proposal.blocks)["sha256"],
        "tasks_left_out": len(proposal.left_out), "left_out": proposal.left_out,
        "blocks": [{
            "task_id": block.task_id, "date": block.date.isoformat(),
            "start_time": block.start.isoformat(), "end_time": block.end.isoformat(),
            "sources": [ref.model_dump() for ref in task_sources.get(block.task_id, [])],
        } for block in proposal.blocks],
    })
    # Pass the candidate and its scheduling inputs to the next graph node for validation.
    return {
        "schedule": proposal.blocks, "left_out": proposal.left_out, "plan_source": source,
        "planning_at": current, "planning_preferences": preferences, "free_slots": slots,
        "capacity_shortfalls": baseline.left_out, "overdue_task_ids": overdue,
    }
