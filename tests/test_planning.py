"""Regression tests for the deterministic planning and validation contract."""

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import config
from agent.calendar.free_slots import compute_free_slots
from agent.calendar.planning import greedy_plan
from agent.models import PlanningPreferences, ScheduleBlock, Slot, SourceRef, Task
from agent.nodes.planner import planner
from agent.nodes.validator import validate_plan


DAY = date(2026, 10, 6)
NEXT_DAY = date(2026, 10, 7)
DEADLINE = date(2026, 10, 8)
PREFERENCES = PlanningPreferences(
    study_day_start=time(8), study_day_end=time(12), max_study_hours_per_day=2,
)


def task(task_id="os", **overrides):
    details = {
        "task_id": task_id, "title": task_id, "course": "OS", "deadline": DEADLINE,
        "effort_hours": 1, "sources": [SourceRef(kind="lms", id="announcement")],
    }
    return Task(**(details | overrides))


def block(task_id="os", day=DAY, start=time(9), end=time(10)):
    return ScheduleBlock(task_id=task_id, date=day, start=start, end=end, reason="Available hour")


def state(**overrides):
    return {
        "planning_at": datetime(2026, 10, 6, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata")),
        "planning_preferences": PREFERENCES,
        "tasks": [task()],
        "free_slots": [
            Slot(date=DAY, start=time(9), end=time(10)),
            Slot(date=DAY, start=time(10), end=time(11)),
            Slot(date=NEXT_DAY, start=time(9), end=time(10)),
        ],
    } | overrides


def test_validator_flags_calendar_overlap_deadline_and_fabricated_task():
    proposal = state(
        schedule=[
            block(start=time(8), end=time(9, 30)),
            block("invented", start=time(9), end=time(10)),
            block(day=DEADLINE),
        ],
    )
    validation = validate_plan(proposal)
    assert not validation.valid
    assert {"V1", "V2", "V3", "V4", "V5", "V6", "V8"} <= {issue.code for issue in validation.issues}


def test_validator_disallows_omitting_schedulable_tasks_as_overload():
    proposal = state(tasks=[task(effort_hours=0.5)], schedule=[], left_out=["os"])
    assert not validate_plan(proposal).valid
    assert not validate_plan({**proposal, "left_out": []}).valid


def test_greedy_respects_priority_partial_slots_and_daily_cap():
    high = task("high", effort_hours=0.75, grade_weight=20)
    low = task("low", effort_hours=1, grade_weight=5)
    available = state()["free_slots"]
    proposal = greedy_plan([low, high], available, max_daily_hours=1, fixed=[])
    assert [(item.task_id, item.date, item.start, item.end) for item in proposal.blocks] == [
        ("high", DAY, time(9), time(9, 45)),
        ("low", DAY, time(9, 45), time(10)),
        ("low", NEXT_DAY, time(9), time(9, 45)),
    ]
    assert proposal.left_out == []


def test_capacity_shortfall_and_late_finish_are_reported_without_invalidation():
    proposal = state(
        tasks=[task(effort_hours=2)], schedule=[block(day=NEXT_DAY)],
        free_slots=[Slot(date=NEXT_DAY, start=time(9), end=time(10))],
        left_out=["os"], capacity_shortfalls=["os"],
    )
    assert validate_plan(proposal).valid
    complete = {**proposal, "tasks": [task()], "left_out": [], "capacity_shortfalls": []}
    result = validate_plan(complete)
    assert result.valid
    assert [(issue.code, issue.severity) for issue in result.issues] == [("V10", "soft")]


def test_replan_keeps_all_fixed_blocks_and_checks_duplicate_tasks():
    fixed = block(day=DAY, start=time(8), end=time(9))
    proposal = state(
        tasks=[task(effort_hours=2)],
        schedule=[fixed, block(day=NEXT_DAY)], previous_schedule=[fixed],
        planner_mode="replan", affected_dates=[NEXT_DAY],
    )
    assert validate_plan(proposal).valid
    broken = {**proposal, "schedule": [block(day=NEXT_DAY)],
              "tasks": [task(title=" Lab  5 "), task("duplicate", title="lab-5")]}
    assert {"V7", "V9"} <= {issue.code for issue in validate_plan(broken).issues}


def test_timezone_cross_midnight_busy_event_is_clipped_to_each_local_day(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Kolkata")
    event = {
        "event_key": "overnight", "title": "Overnight event",
        "start": datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc),
        "end": datetime(2026, 10, 5, 19, 30, tzinfo=timezone.utc),
    }
    before_midnight = compute_free_slots(
        [event], date(2026, 10, 5), date(2026, 10, 5), tmp_path / "missing.json",
        day_start_str="23:00", day_end_str="23:59", slot_minutes=30,
    )
    after_midnight = compute_free_slots(
        [event], DAY, DAY, tmp_path / "missing.json",
        day_start_str="00:00", day_end_str="02:00", slot_minutes=30,
    )
    assert [(slot.start, slot.end) for slot in before_midnight] == [(time(23), time(23, 30))]
    assert [(slot.start, slot.end) for slot in after_midnight] == [(time(1), time(1, 30)), (time(1, 30), time(2))]


def test_unavailable_calendar_produces_no_unverified_study_blocks(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    update = planner(state(source_status={"calendar": "unavailable"}))
    assert update["schedule"] == []
    assert update["left_out"] == ["os"]


def test_planner_skips_elapsed_slots_overdue_tasks_and_no_study_days(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "SLOT_MINUTES", 30)
    prefs = PREFERENCES.model_copy(update={"no_study_days": {"wed"}})
    proposal = state(
        tasks=[task(deadline=NEXT_DAY, effort_hours=0.5), task("past", deadline=DAY)],
        planning_preferences=prefs,
        busy_events=[{
            "event_key": "class", "title": "Class",
            "start": datetime(2026, 10, 6, 8, 30),
            "end": datetime(2026, 10, 6, 9, 30),
        }],
    )
    update = planner(proposal)
    assert update["overdue_task_ids"] == ["past"]
    assert [(item.date, item.start, item.end) for item in update["schedule"]] == [
        (DAY, time(9, 30), time(10)),
    ]
    assert all(slot.date == DAY and slot.start >= time(9, 30) for slot in update["free_slots"])
