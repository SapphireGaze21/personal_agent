"""Render the validated study plan and its source and decision details."""

from collections import defaultdict

import config

from agent.calendar.planning import block_seconds, effort_seconds
from agent.state import AgentState
from agent.trace import emit_event, trace_text, traced_node


@traced_node("output")
def output_formatter(state: AgentState) -> dict:
    if state.get("route", "plan") != "plan":
        message = {
            "unclear": "Would you like a study plan or to change a calendar event?",
            "command": "Calendar changes are outside this planning run. Ask for a study plan to continue.",
        }.get(state["route"], "Ask for a study plan to continue.")
        return {"plan_output": message}

    tasks = {task.task_id: task for task in state.get("tasks", [])}
    schedule = state.get("schedule", [])
    validation = state.get("validation")
    valid = validation is not None and validation.valid
    lines = ["\nACADEMIC WORKFLOW AGENT — GENERATED PLAN"]
    if valid and schedule:
        lines.append(f"Schedule ({len(schedule)} blocks, {state.get('plan_source', 'greedy')})")
        previous_day = None
        for block in schedule:
            if block.date != previous_day:
                lines.append(f"\n{block.date:%A, %d %B %Y}")
                previous_day = block.date
            task = tasks.get(block.task_id)
            title = task.title if task else block.task_id
            sources = ", ".join(f"{source.kind}:{source.id}" for source in task.sources) if task else ""
            start = block.start.isoformat() if block.start.second or block.start.microsecond else block.start.strftime("%H:%M")
            end = block.end.isoformat() if block.end.second or block.end.microsecond else block.end.strftime("%H:%M")
            lines.append(f"  {start}–{end}  {title}")
            lines.append(f"    {block.reason}" + (f" [{sources}]" if sources else ""))
    elif not tasks:
        lines.append("No academic tasks were extracted from the available sources.")
    elif valid:
        lines.append("No study blocks fit the available time.")
    else:
        lines.append("No validated schedule is available. Review the validation issues below.")

    if state.get("conflicts"):
        lines.append("\nDeadline decisions")
        for conflict in state["conflicts"]:
            task = tasks.get(conflict.task_id)
            date = conflict.final or conflict.proposed
            lines.append(f"  {task.title if task else conflict.task_id} · {date} ({conflict.status})")
            lines.append(f"    Proposed {conflict.proposed}. {conflict.reason}")
    if state.get("duplicate_groups"):
        lines.append("\nMerged tasks")
        for group in state["duplicate_groups"]:
            lines.append(f"  {group.merged_title} · {len(group.task_ids)} tasks. {group.reason}")

    warnings = list(state.get("warnings", []))
    warnings.extend(f"{name.title()} source unavailable." for name, status in state.get("source_status", {}).items()
                    if status == "unavailable")
    warnings.extend(f"Low-confidence source for {task.title}. Review its details." for task in tasks.values()
                    if task.trust == "low")
    warnings.extend(f"Deadline already passed for {tasks[task_id].title}." for task_id in state.get("overdue_task_ids", [])
                    if task_id in tasks)

    if valid:
        scheduled = defaultdict(float)
        for block in schedule:
            scheduled[block.task_id] += block_seconds(block)
        for task_id in state.get("left_out", []):
            task = tasks.get(task_id)
            if task is None:
                continue
            if task.sources:
                remaining_hours = max(0, effort_seconds(task) - scheduled[task_id]) / 3600
                warnings.append(f"Overload for {task.title} · {remaining_hours:.2f}h still to schedule.")
            else:
                warnings.append(f"{task.title} has no source references and was left unscheduled.")

    if validation:
        if not config.VALIDATOR_ENABLED:
            lines.append("\nValidation is disabled.")
        else:
            lines.append("\nValidation passed." if valid else "\nValidation failed.")
        warnings.extend(f"{issue.code} · {issue.message}" for issue in validation.issues)
    if warnings:
        lines.append("\nWarnings")
        for warning in dict.fromkeys(warnings):
            lines.append(f"  • {warning}")
            emit_event("warning", "output", "Warning shown in final plan", {"message": trace_text(warning)})
    return {"plan_output": "\n".join(lines)}
