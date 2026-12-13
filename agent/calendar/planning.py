"""Calendar-aware scheduling shared by the planner and validator."""

from collections import defaultdict
from datetime import datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

import config
from agent.models import PlanProposal, ScheduleBlock, Slot, Task


def planning_time(state) -> datetime:
    zone = ZoneInfo(config.TIMEZONE)
    timestamp = state.get("planning_at")
    if timestamp is None:
        return datetime.now(zone)
    return timestamp.astimezone(zone) if timestamp.tzinfo else timestamp.replace(tzinfo=zone)


def fixed_blocks(state) -> list[ScheduleBlock]:
    if state.get("planner_mode") != "replan":
        return []
    affected = set(state.get("affected_dates", []))
    return [block for block in state.get("previous_schedule", []) if block.date not in affected]


def time_seconds(value: time) -> float:
    return value.hour * 3600 + value.minute * 60 + value.second + value.microsecond / 1_000_000


def effort_seconds(task: Task) -> int:
    hours = task.effort_hours
    if hours is None or not math.isfinite(hours) or hours <= 0:
        hours = 2.0
    return math.ceil(hours * 3600)


def block_seconds(block: ScheduleBlock) -> float:
    return time_seconds(block.end) - time_seconds(block.start)


def greedy_plan(
    tasks: list[Task], slots: list[Slot], max_daily_hours: float,
    fixed: list[ScheduleBlock],
) -> PlanProposal:
    """Allocate available time by deadline, grade weight, then effort."""
    used_by_day = defaultdict(float)
    used_by_task = defaultdict(float)
    blocks = list(fixed)
    for block in fixed:
        duration = block_seconds(block)
        used_by_day[block.date] += duration
        used_by_task[block.task_id] += duration

    # Keep the unused tail of a slot available to the next task after a partial allocation.
    available = [
        (slot.date, datetime.combine(slot.date, slot.start), datetime.combine(slot.date, slot.end))
        for slot in sorted(slots, key=lambda slot: (slot.date, slot.start))
    ]
    ordered = sorted(tasks, key=lambda task: (
        task.deadline is None, task.deadline, -(task.grade_weight or 0),
        -effort_seconds(task), task.task_id,
    ))
    left_out = []
    for task in ordered:
        remaining = effort_seconds(task) - used_by_task[task.task_id]
        if task.sources:
            for index, (day, start, end) in enumerate(available):
                if remaining <= 0 or (task.deadline is not None and day >= task.deadline):
                    break
                duration = min(
                    remaining, (end - start).total_seconds(),
                    max_daily_hours * 3600 - used_by_day[day],
                )
                if duration <= 0:
                    continue
                stop = start + timedelta(seconds=duration)
                blocks.append(ScheduleBlock(
                    task_id=task.task_id, date=day, start=start.time(), end=stop.time(),
                    reason="Allocated the earliest available time in deadline and grade-weight order.",
                ))
                available[index] = (day, stop, end)
                used_by_day[day] += duration
                remaining -= duration
        if remaining > 0:
            left_out.append(task.task_id)
    return PlanProposal(blocks=sorted(blocks, key=lambda block: (block.date, block.start)), left_out=left_out)
