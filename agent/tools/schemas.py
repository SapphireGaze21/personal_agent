"""
Tool schemas — the "menu items" the orchestrator LLM sees via bind_tools().

Moved here from agent/nodes/orchestrator.py (Step 3) so the registry can attach
each one to its ToolEntry without a circular import (orchestrator imports registry;
registry must not import orchestrator).

IMPORTANT: bind_tools() uses the CLASS NAME as the tool name the LLM sees, so these
classes keep the exact snake_case tool names. registry.py imports them under
`...Args` aliases so they don't clash with the tool functions of the same name.

Each schema only has a `reason` (or `summary`) field: the LLM picks WHICH tool to
run and WHY, but never passes data. dispatch reads the real data from state.
"""

from pydantic import BaseModel, Field


class classify_emails(BaseModel):
    """Classifies raw emails as academic or not academic."""
    reason: str = Field(description="One sentence explaining why you are classifying emails now.")


class extract_tasks(BaseModel):
    """Extracts structured academic tasks from academic emails and LMS announcements."""
    reason: str = Field(description="One sentence explaining why you are extracting tasks now.")


class check_duplicates(BaseModel):
    """Detects tasks from email and LMS that describe the same deliverable and merges them."""
    reason: str = Field(description="One sentence explaining why you are checking duplicates now.")


class resolve_conflicts(BaseModel):
    """Proposes deadline resolutions for tasks with conflicting dates from different sources."""
    reason: str = Field(description="One sentence explaining why you are resolving conflicts now.")


class estimate_effort(BaseModel):
    """Estimates study hours needed for each extracted task."""
    reason: str = Field(description="One sentence explaining why you are estimating effort now.")


class finish(BaseModel):
    """Ends the orchestrator loop when all emails are classified, tasks extracted, duplicates merged, conflicts resolved, and effort estimated."""
    summary: str = Field(description="One sentence summarizing all processing completed.")
