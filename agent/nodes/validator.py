"""Validate schedule proposals with deterministic rules V1–V10."""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
import re

import config
from agent.calendar.planning import block_seconds, effort_seconds, fixed_blocks, planning_time, time_seconds
from agent.models import ValidationIssue, ValidationResult
from agent.state import AgentState
from agent.trace import emit_event, trace_text, traced_node

EFFORT_TOLERANCE_SECONDS = 30 * 60
VALIDATION_CODES = tuple(f"V{number}" for number in range(1, 11))


def validate_plan(state: AgentState) -> ValidationResult:
    """Check a typed proposal against tasks, available slots, and a previous plan."""
    schedule = state.get("schedule", [])
    tasks = {task.task_id: task for task in state.get("tasks", [])}
    current = planning_time(state)
    preferences = state.get("planning_preferences")
    daily_limit = preferences.max_study_hours_per_day if preferences else config.MAX_STUDY_HOURS_PER_DAY
    issues: list[ValidationIssue] = []
    slots = defaultdict(list)
    for slot in state.get("free_slots", []):
        slots[slot.date].append(slot)

    replan = state.get("planner_mode") == "replan"
    affected = set(state.get("affected_dates", []))
    if replan:
        actual = Counter(block.model_dump_json() for block in schedule if block.date not in affected)
        expected = Counter(block.model_dump_json() for block in fixed_blocks(state))
        if actual != expected:
            issues.append(ValidationIssue(code="V9", severity="hard", message="Blocks outside the affected dates changed."))

    daily_seconds = defaultdict(float)
    task_seconds = defaultdict(float)
    last_end = {}
    weekly_days = defaultdict(set)
    by_day = defaultdict(list)
    for index, block in enumerate(schedule):
        by_day[block.date].append((index, block))
        task = tasks.get(block.task_id)
        mutable = not replan or block.date in affected
        duration = block_seconds(block)
        local_times = block.start.tzinfo is None and block.end.tzinfo is None
        fits = local_times and duration > 0 and any(
            slot.start <= block.start < block.end <= slot.end for slot in slots[block.date]
        )
        if duration <= 0 or not local_times or (mutable and not fits):
            issues.append(ValidationIssue(
                code="V2", severity="hard", block_index=index,
                message=f"Block for {block.task_id} must fit inside one free slot using increasing local times.",
            ))
        if task is None or not task.sources:
            issues.append(ValidationIssue(
                code="V4", severity="hard", block_index=index,
                message=f"Task {block.task_id} has no matching task with source references.",
            ))
        elif mutable and task.deadline and block.date >= task.deadline:
            issues.append(ValidationIssue(
                code="V3", severity="hard", block_index=index,
                message=f"Block for {task.task_id} must end before {task.deadline.isoformat()}.",
            ))

        if mutable and local_times and (block.date, block.start) < (current.date(), current.time()):
            issues.append(ValidationIssue(
                code="V8", severity="hard", block_index=index, message="Block starts in the past.",
            ))
        if duration > 0 and local_times:
            daily_seconds[block.date] += duration
            task_seconds[block.task_id] += duration
            end = datetime.combine(block.date, block.end)
            last_end[block.task_id] = max(last_end.get(block.task_id, end), end)
            weekly_days[block.date.isocalendar()[:2]].add(block.date)

    for day, entries in by_day.items():
        latest_end = -1
        for index, block in sorted(entries, key=lambda entry: time_seconds(entry[1].start)):
            if time_seconds(block.start) < latest_end:
                issues.append(ValidationIssue(
                    code="V1", severity="hard", block_index=index, message=f"Schedule blocks overlap on {day}.",
                ))
            latest_end = max(latest_end, time_seconds(block.end))
        if (not replan or day in affected) and daily_seconds[day] > daily_limit * 3600 + 0.001:
            issues.append(ValidationIssue(
                code="V6", severity="hard", message=f"{day} exceeds the {daily_limit:g}-hour study cap.",
            ))

    claimed_shortfalls = set(state.get("left_out", []))
    capacity_shortfalls = set(state.get("capacity_shortfalls", []))
    overdue = set(state.get("overdue_task_ids", []))
    for task_id in sorted(claimed_shortfalls - tasks.keys()):
        issues.append(ValidationIssue(code="V5", severity="hard", message=f"Unknown task listed as left out: {task_id}."))
    duplicate_keys = set()
    for task in tasks.values():
        task_id = task.task_id
        required = effort_seconds(task)
        scheduled = task_seconds[task_id]
        remainder = required - scheduled
        claimed = task_id in claimed_shortfalls
        capacity_limited = task_id in capacity_shortfalls
        if task_id not in overdue and (
            remainder < -EFFORT_TOLERANCE_SECONDS
            or (claimed and (not capacity_limited or remainder <= 0.001))
            or (not claimed and (
                remainder > EFFORT_TOLERANCE_SECONDS or scheduled <= 0
                or (capacity_limited and remainder > 0.001)
            ))
        ):
            issues.append(ValidationIssue(
                code="V5", severity="hard",
                message=f"Task {task_id} has {scheduled / 3600:g}h scheduled for {required / 3600:g}h of effort.",
            ))

        key = (
            re.sub(r"[\W_]+", " ", task.title.casefold()).strip(),
            re.sub(r"[\W_]+", " ", (task.course or "").casefold()).strip(),
            task.deadline,
        )
        if key in duplicate_keys:
            issues.append(ValidationIssue(code="V7", severity="hard", message=f"Duplicate task: {task_id}."))
        duplicate_keys.add(key)

        if task.deadline and task_id in last_end and not claimed and (
            timedelta(0) < datetime.combine(task.deadline, time.min) - last_end[task_id] < timedelta(days=1)
        ):
            issues.append(ValidationIssue(
                code="V10", severity="soft", message=f"Task {task_id} finishes less than a day before its deadline.",
            ))

    for (year, week), dates in sorted(weekly_days.items()):
        if len(dates) == 7:
            issues.append(ValidationIssue(
                code="V10", severity="soft", message=f"Week {week} of {year} has no rest day.",
            ))

    return ValidationResult(valid=all(issue.severity != "hard" for issue in issues), issues=issues)


@traced_node("validator")
def validator(state: AgentState) -> dict:
    enabled = config.VALIDATOR_ENABLED
    result = validate_plan(state) if enabled else ValidationResult(valid=True)
    attempt = state.get("retry_count", 0) + 1
    issue_codes = {issue.code for issue in result.issues}
    emit_event("validation", "validator", "Validate study schedule", {
        "attempt": attempt, "valid": result.valid, "enabled": enabled,
        "rules": {code: ("issue" if code in issue_codes else "passed") if enabled else "skipped"
                  for code in VALIDATION_CODES},
        "issues": [{**issue.model_dump(), "message": trace_text(issue.message)} for issue in result.issues],
        "block_count": len(state.get("schedule", [])),
    }, status="ok" if result.valid else "error")
    updates = {"validation": result}
    if not result.valid:
        retry = state.get("plan_source") == "llm"
        emit_event("failure", "validator", "Schedule failed hard validation", {
            "class": "validator_hard_fail", "component": "validator",
            "attempt": attempt, "max_attempts": max(1, config.MAX_PLAN_RETRIES),
            "recovered": False, "recovery_action": "replan" if retry else "show_issues",
            "issue_codes": sorted(issue_codes),
        }, status="error")
        if retry:
            updates["retry_count"] = attempt
    return updates


def route_after_validation(state: AgentState) -> str:
    if not state["validation"].valid and state.get("plan_source") == "llm":
        return "planner"
    return "output"
