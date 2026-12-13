"""
Tool Registry — allowlist and metadata for orchestrator tools.

Milestone: M2 (Router + Orchestrator Skeleton)

Maps tool names to their callables, prerequisites, model tier,
and a short description used in the workspace-status prompt.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Callable, Any, Dict, List, Optional, Type

from pydantic import BaseModel

from ..models import EmailVerdict
from .email_classifier import classify_emails
from .task_extractor import extract_tasks
from .duplicate_checker import check_duplicates
from .conflict_resolver import resolve_conflicts
from .effort_estimator import estimate_effort

# Step 3: the menu items (Pydantic schemas) the orchestrator LLM sees.
# Imported with an `...Args` alias because the class names are the same as the
# tool functions above (the class name IS the tool name the LLM sees).
from .schemas import (
    classify_emails as ClassifyEmailsArgs,
    extract_tasks as ExtractTasksArgs,
    check_duplicates as CheckDuplicatesArgs,
    resolve_conflicts as ResolveConflictsArgs,
    estimate_effort as EstimateEffortArgs,
    finish as FinishArgs,
)

@dataclass #no need to write init
class ToolResult:
    updates: Dict[str,Any]
    summary: str

@dataclass
class ToolEntry:
    name: str
    fn: Callable[..., Any]
    model_tier: str                     # "small" | "large" | "none"
    description: str
    prerequisites: List[str] = field(default_factory=list)  # field names that must be non-empty

    args_schema: Optional[Type[BaseModel]] = None #the Pydantic class the orchestrator LLM sees as a tool
    run: Optional[Callable[[dict, List[str]], ToolResult]] = None #This tool's recipe card, the function dispatch calls to run it


# ─── Step 4: Runners (recipe cards) ──────────────────────────────────────────
# Every runner has the SAME shape:   (state, warnings) -> ToolResult
#   1. READ what the tool needs from state
#   2. CALL the real tool function
#   3. WRITE a one-line summary for the orchestrator LLM
#   4. RETURN ToolResult(updates=..., summary=...)
# Runners never touch `messages` and never mutate `state`; dispatch handles that.
# `warnings` is an empty list from dispatch; tools append new warnings into it.
# The logic is moved 1:1 from the old if/elif branches in dispatch (orchestrator.py).


def _run_classify_emails(state: dict, warnings: List[str]) -> ToolResult:
    raw_emails = state.get("raw_emails", [])
    verdicts = classify_emails(raw_emails)

    academic_count = sum(1 for v in verdicts.values() if v.is_academic)
    non_academic_count = len(verdicts) - academic_count
    summary = f"Classified {len(verdicts)} emails: {academic_count} academic, {non_academic_count} non-academic."

    return ToolResult(updates={"email_verdicts": verdicts}, summary=summary)


def _run_extract_tasks(state: dict, warnings: List[str]) -> ToolResult:
    raw_emails = state.get("raw_emails", [])
    verdicts = state.get("email_verdicts", {})
    # Keep only academic emails. An email with no verdict yet counts as academic
    # (safe default: better to extract one extra task than miss a deadline).
    academic_emails = [
        e for e in raw_emails
        if verdicts.get(e.id, EmailVerdict(email_id=e.id, is_academic=True, reason="")).is_academic
    ]
    raw_lms = state.get("raw_lms", [])

    # Same tool, called twice: once per source kind
    tasks_email = extract_tasks(academic_emails, source_kind="email", warnings=warnings)
    tasks_lms = extract_tasks(raw_lms, source_kind="lms", warnings=warnings)
    all_tasks = list(state.get("tasks", [])) + tasks_email + tasks_lms

    summary = f"Extracted {len(tasks_email + tasks_lms)} tasks ({len(tasks_email)} from emails, {len(tasks_lms)} from LMS)."
    return ToolResult(updates={"tasks": all_tasks, "tasks_extracted": True}, summary=summary)


def _run_check_duplicates(state: dict, warnings: List[str]) -> ToolResult:
    tasks = state.get("tasks", [])
    deduped_tasks, groups = check_duplicates(tasks, warnings)   # tool appends to warnings

    summary = f"Checked duplicates: merged {len(groups)} group(s), {len(deduped_tasks)} unique task(s) remaining."
    return ToolResult(
        updates={"tasks": deduped_tasks, "duplicate_groups": groups, "dedup_done": True},
        summary=summary,
    )


def _run_resolve_conflicts(state: dict, warnings: List[str]) -> ToolResult:
    tasks = state.get("tasks", [])
    updated_tasks, conflicts = resolve_conflicts(tasks, warnings)

    summary = f"Resolved conflicts: proposed deadlines for {len(conflicts)} conflict(s)."
    return ToolResult(
        updates={"tasks": updated_tasks, "conflicts": conflicts, "conflicts_done": True},
        summary=summary,
    )


def _run_estimate_effort(state: dict, warnings: List[str]) -> ToolResult:
    tasks = state.get("tasks", [])
    updated_tasks = estimate_effort(tasks, warnings)

    # Tasks may be Pydantic objects or dicts — handle both
    filled = sum(
        1 for t in updated_tasks
        if (t.effort_hours if hasattr(t, "effort_hours") else t.get("effort_hours")) is not None
    )
    summary = f"Estimated effort: {filled}/{len(updated_tasks)} task(s) have effort hours assigned."
    return ToolResult(updates={"tasks": updated_tasks}, summary=summary)


def _run_finish(state: dict, warnings: List[str]) -> ToolResult:
    # The summary is written by the orchestrator LLM in its tool-call args.
    # Runners only get `state`, so read it from the pending call stored there.
    args = (state.get("pending_tool_call") or {}).get("args", {})
    summary = args.get("summary", "Orchestrator finished processing data.")
    return ToolResult(updates={"orchestrator_done": True}, summary=summary)


# Registry of all allowed tools (the policy gate checks against this)
TOOL_REGISTRY: Dict[str, ToolEntry] = {
    "classify_emails": ToolEntry(
        name="classify_emails",
        fn=classify_emails,
        model_tier="small",
        description="Classifies each raw email as academic or not academic.",
        prerequisites=[],
        run=_run_classify_emails,
        args_schema=ClassifyEmailsArgs,
    ),
    "extract_tasks": ToolEntry(
        name="extract_tasks",
        fn=extract_tasks,
        model_tier="small",
        description="Extracts structured tasks (title, deadline, type) from academic text.",
        prerequisites=[],
        run=_run_extract_tasks,
        args_schema=ExtractTasksArgs,
    ),
    "check_duplicates": ToolEntry(
        name="check_duplicates",
        fn=check_duplicates,
        model_tier="small",
        description="Detects tasks from email and LMS that describe the same deliverable.",
        prerequisites=["tasks"],
        run=_run_check_duplicates,
        args_schema=CheckDuplicatesArgs,
    ),
    "resolve_conflicts": ToolEntry(
        name="resolve_conflicts",
        fn=resolve_conflicts,
        model_tier="none",
        description="proposes a deadline; a human confirms later",
        prerequisites=["tasks"],
        run=_run_resolve_conflicts,
        args_schema=ResolveConflictsArgs,
    ),
    "estimate_effort": ToolEntry(
        name="estimate_effort",
        fn=estimate_effort,
        model_tier="small",
        description="Estimates how many hours each task will take.",
        prerequisites=["tasks"],
        run=_run_estimate_effort,
        args_schema=EstimateEffortArgs,
    ),
    "finish": ToolEntry(
        name="finish",
        fn=lambda *args, **kwargs: None,  # no-op callable
        model_tier="none",
        description="Ends the orchestrator loop and passes control to the planner.",
        prerequisites=[],
        run=_run_finish,
        args_schema=FinishArgs,
    ),
}


def get_tool(name: str) -> Optional[ToolEntry]:
    """Retrieve a ToolEntry by name, or None if not registered."""
    return TOOL_REGISTRY.get(name)


def all_tool_names() -> List[str]:
    """Return the full list of allowed tool names."""
    return list(TOOL_REGISTRY.keys())
