"""
Pydantic data contracts — every value that crosses a node boundary.

Milestone: M0 (Foundation)

Every value that crosses a node boundary is a Pydantic model.
Invalid data raises an error at the boundary instead of failing three nodes later.
"""

from __future__ import annotations
from datetime import date, datetime, time
from typing import Literal, List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator


# ─── Raw Input Models (for Data Providers) ───────────────────

class RawEmail(BaseModel):
    id: str
    subject: str
    sender: str
    date: str
    body: str


class RawLMSItem(BaseModel):
    id: str
    title: str
    course: str
    date: str
    content: str


class RawDoc(BaseModel):
    id: str
    filename: str
    content: str


# ─── Source Tracking & Provenance ───────────────────────────

class SourceRef(BaseModel):
    kind: Literal["email", "lms", "doc", "calendar"]
    id: str


class DeadlineClaim(BaseModel):
    value: date
    source: SourceRef
    source_time: Optional[datetime] = None  # when that source was written / sent


# ─── Academic Task Model ────────────────────────────────────

class Task(BaseModel):
    task_id: str                      # stable id assigned after dedup/merge
    title: str
    course: Optional[str] = None
    task_type: Literal["assignment", "exam", "lab", "quiz", "reading", "viva", "other"] = "assignment"
    deadline: Optional[date] = None   # final value, set after conflict resolution
    deadline_claims: List[DeadlineClaim] = Field(default_factory=list)
    effort_hours: Optional[float] = None
    effort_reason: Optional[str] = None
    effort_confidence: Optional[float] = None  # 0 to 1
    grade_weight: Optional[float] = None       # percent of final grade, if known
    sources: List[SourceRef] = Field(default_factory=list)  # >1 means merged duplicates
    trust: Literal["normal", "low"] = "normal"  # low if source had injection pattern
    notes: Optional[str] = None


# ─── Email Verdict (email_classifier tool) ──────────────────

class EmailVerdict(BaseModel):
    email_id: str
    is_academic: bool
    reason: str


# ─── Duplicate Groups & Deduplication ───────────────────────

class DuplicateGroup(BaseModel):
    task_ids: List[str]               # two or more ids that are the same deliverable
    merged_title: str
    confidence: float
    reason: str


class DuplicateResult(BaseModel):
    groups: List[DuplicateGroup] = Field(default_factory=list)


# ─── Conflict Resolution ────────────────────────────────────

class ConflictRecord(BaseModel):
    task_id: str
    field: Literal["deadline", "title", "type"] = "deadline"
    claims: List[DeadlineClaim]
    proposed: str
    reason: str                       # always shown to the student
    status: Literal["pending", "confirmed", "overridden", "auto_accepted"] = "pending"
    final: Optional[str] = None
    chosen: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _sync_proposed_chosen(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "proposed" not in data and "chosen" in data:
                data["proposed"] = data["chosen"]
            elif "chosen" not in data and "proposed" in data:
                data["chosen"] = data["proposed"]
        return data


# ─── Router Decision ────────────────────────────────────────

class RouterDecision(BaseModel):
    route: Literal["plan", "command", "unclear"]
    confidence: float
    reason: str


# ─── Command Intent (command flow) ──────────────────────────

class CommandIntent(BaseModel):
    action: Literal["cancel", "move", "reschedule", "unknown"]
    target_text: str                  # e.g. "OS class"
    date: Optional[date] = None
    new_start: Optional[time] = None
    new_end: Optional[time] = None
    confidence: float = 1.0


# ─── Calendar & Scheduling Models ───────────────────────────

class CalendarEvent(BaseModel):
    event_key: str                    # calendar_id + event_id + instance_date
    title: str
    start: datetime
    end: datetime
    recurring: bool = False


class Slot(BaseModel):
    date: date
    start: time
    end: time


class PlanningPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    study_day_start: time
    study_day_end: time
    no_study_days: set[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(default_factory=set)
    max_study_hours_per_day: float = Field(ge=0, le=24)

    @model_validator(mode="after")
    def check_study_window(self):
        if (
            self.study_day_start.tzinfo is not None
            or self.study_day_end.tzinfo is not None
            or self.study_day_start >= self.study_day_end
        ):
            raise ValueError("Study hours must be local times in an increasing daily window")
        return self


class ScheduleBlock(BaseModel):
    task_id: str                      # checked against Task.task_id
    date: date
    start: time
    end: time
    reason: str = Field(min_length=1)


class PlanProposal(BaseModel):
    blocks: List[ScheduleBlock]
    left_out: List[str]


# ─── Validation Result ──────────────────────────────────────

class ValidationIssue(BaseModel):
    code: str                         # V1 .. V10
    severity: Literal["hard", "soft"]
    message: str
    block_index: Optional[int] = None


class ValidationResult(BaseModel):
    valid: bool
    issues: List[ValidationIssue] = Field(default_factory=list)


# ─── Traceability Contract Models (Section 11) ──────────────

EventType = Literal[
    "run_start", "run_end", "route_decision", "ingest_source", "guard_scan",
    "span_start", "node_span", "llm_call", "llm_decision", "gate_decision", "tool_call", "tool_result", "state_update",
    "retrieval", "memory_read", "memory_write", "mcp_call",
    "dedup_decision", "conflict_resolution", "effort_estimate",
    "plan_proposed", "validation", "retry", "fallback",
    "command_intent", "target_resolution", "human_interrupt", "write_action",
    "failure", "warning",
]


class TraceEvent(BaseModel):
    event_id: str
    run_id: str
    seq: int                          # 1, 2, 3 ... strictly increasing
    ts: datetime                      # timezone-aware
    node: str                         # graph node or tool name
    event_type: EventType
    status: Literal["ok", "error", "blocked", "fallback", "declined", "paused"] = "ok"
    parent_event_id: Optional[str] = None
    duration_ms: Optional[int] = None
    summary: str
    detail: dict = Field(default_factory=dict)
    source_refs: List[SourceRef] = Field(default_factory=list)
    contains_untrusted: bool = False


class ContextManifest(BaseModel):
    emails: List[str] = Field(default_factory=list)
    lms_items: List[str] = Field(default_factory=list)
    docs: List[str] = Field(default_factory=list)
    tasks: List[str] = Field(default_factory=list)
    retrieved: List[str] = Field(default_factory=list)
    calendar_dates: List[date] = Field(default_factory=list)
    untrusted_ids: List[str] = Field(default_factory=list)
