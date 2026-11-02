"""
Tool Registry — allowlist and metadata for orchestrator tools.

Milestone: M2 (Router + Orchestrator Skeleton)

Maps tool names to their callables, prerequisites, model tier,
and a short description used in the workspace-status prompt.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Callable, Any, Dict, List, Optional

from .email_classifier import classify_emails
from .task_extractor import extract_tasks
from .duplicate_checker import check_duplicates
from .conflict_resolver import resolve_conflicts
from .effort_estimator import estimate_effort


@dataclass
class ToolEntry:
    name: str
    fn: Callable[..., Any]
    model_tier: str                     # "small" | "large" | "none"
    description: str
    prerequisites: List[str] = field(default_factory=list)  # field names that must be non-empty


# Registry of all allowed tools (the policy gate checks against this)
TOOL_REGISTRY: Dict[str, ToolEntry] = {
    "classify_emails": ToolEntry(
        name="classify_emails",
        fn=classify_emails,
        model_tier="small",
        description="Classifies each raw email as academic or not academic.",
        prerequisites=[],
    ),
    "extract_tasks": ToolEntry(
        name="extract_tasks",
        fn=extract_tasks,
        model_tier="small",
        description="Extracts structured tasks (title, deadline, type) from academic text.",
        prerequisites=[],
    ),
    "check_duplicates": ToolEntry(
        name="check_duplicates",
        fn=check_duplicates,
        model_tier="large",
        description="Detects tasks from email and LMS that describe the same deliverable.",
        prerequisites=["tasks"],
    ),
    "resolve_conflicts": ToolEntry(
        name="resolve_conflicts",
        fn=resolve_conflicts,
        model_tier="small",
        description="Resolves conflicting deadline claims between sources.",
        prerequisites=["tasks"],
    ),
    "estimate_effort": ToolEntry(
        name="estimate_effort",
        fn=estimate_effort,
        model_tier="small",
        description="Estimates how many hours each task will take.",
        prerequisites=["tasks"],
    ),
    "finish": ToolEntry(
        name="finish",
        fn=lambda *args, **kwargs: None,  # no-op callable
        model_tier="none",
        description="Ends the orchestrator loop and passes control to the planner.",
        prerequisites=[],
    ),
}


def get_tool(name: str) -> Optional[ToolEntry]:
    """Retrieve a ToolEntry by name, or None if not registered."""
    return TOOL_REGISTRY.get(name)


def all_tool_names() -> List[str]:
    """Return the full list of allowed tool names."""
    return list(TOOL_REGISTRY.keys())
