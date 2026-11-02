"""
Duplicate Checker tool — detects tasks that are the same deliverable.

Milestone: M2 stub / M4 full implementation

The LLM reads the entire task list and groups tasks it considers the same
deliverable. Python only validates the groups and performs the mechanical merge.

Conservative merge: threshold >= 0.7, never merge when unsure.
"""

from __future__ import annotations
import os
import uuid
from typing import List, Dict, Tuple
from langchain_groq import ChatGroq
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

import config
from ..models import Task, DuplicateGroup, DuplicateResult, SourceRef


def _get_dedup_llm() -> ChatGroq:
    api_key = config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
    return ChatGroq(
        model=config.DEDUP_MODEL,
        temperature=0.0,
        max_tokens=2048,
        groq_api_key=api_key or "mock_key",
    )


def _validate_groups(groups: List[DuplicateGroup], task_ids: set) -> Tuple[List[DuplicateGroup], List[str]]:
    """Validate LLM-returned duplicate groups.

    Rules:
    - Every task_id in a group must exist.
    - No task_id may appear in more than one group.
    - Each group must have at least 2 ids.

    Returns:
        (valid_groups, error_messages)
    """
    errors: List[str] = []
    seen_ids: set = set()
    valid: List[DuplicateGroup] = []

    for grp in groups:
        grp_errors = []

        # Check all ids exist
        for tid in grp.task_ids:
            if tid not in task_ids:
                grp_errors.append(f"Unknown task_id '{tid}' in group")
            if tid in seen_ids:
                grp_errors.append(f"task_id '{tid}' appears in multiple groups")

        # Check group has at least 2 ids
        if len(grp.task_ids) < 2:
            grp_errors.append(f"Group '{grp.merged_title}' has fewer than 2 task ids")

        if grp_errors:
            errors.extend(grp_errors)
        else:
            valid.append(grp)
            seen_ids.update(grp.task_ids)

    return valid, errors


def _merge_task_group(group: DuplicateGroup, task_map: Dict[str, Task]) -> Task:
    """Mechanically merge tasks identified as duplicates.

    The LLM provides merged_title. Python does the union of sources,
    deadline_claims, and picks a stable task_id.
    """
    tasks_in_group = [task_map[tid] for tid in group.task_ids if tid in task_map]
    if not tasks_in_group:
        return task_map[group.task_ids[0]]

    base = tasks_in_group[0]

    # Union of all sources (traceability: which source each came from)
    all_sources: List[SourceRef] = []
    seen_source_keys = set()
    for t in tasks_in_group:
        for src in t.sources:
            key = f"{src.kind}:{src.id}"
            if key not in seen_source_keys:
                all_sources.append(src)
                seen_source_keys.add(key)

    # Union of all deadline claims
    all_claims = []
    seen_claim_keys = set()
    for t in tasks_in_group:
        for cl in t.deadline_claims:
            key = f"{cl.source.kind}:{cl.source.id}:{cl.value}"
            if key not in seen_claim_keys:
                all_claims.append(cl)
                seen_claim_keys.add(key)

    # Trust: if any source was flagged, the merged task is low trust
    trust = "low" if any(t.trust == "low" for t in tasks_in_group) else "normal"

    return Task(
        task_id=base.task_id,
        title=group.merged_title,
        course=base.course,
        task_type=base.task_type,
        deadline=base.deadline,           # deadline resolution happens later in conflict_resolver
        deadline_claims=all_claims,
        effort_hours=base.effort_hours,
        effort_reason=base.effort_reason,
        effort_confidence=base.effort_confidence,
        grade_weight=base.grade_weight,
        sources=all_sources,
        trust=trust,
        notes=base.notes,
    )


def check_duplicates(
    tasks: List[Task],
    warnings: List[str],
) -> Tuple[List[Task], List[DuplicateGroup]]:
    """Run duplicate detection on the task list.

    Args:
        tasks: Current extracted task list.
        warnings: Mutable list to append warnings to.

    Returns:
        (deduplicated_tasks, duplicate_groups_found)
    """
    if not config.DUPLICATE_CHECK_ENABLED:
        return tasks, []

    if len(tasks) < 2:
        return tasks, []

    api_key = config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
    if not api_key:
        return tasks, []

    task_map = {t.task_id: t for t in tasks}
    task_ids_set = set(task_map.keys())

    # Build compact task list for the LLM (avoid sending full bodies)
    compact_rows = []
    for t in tasks:
        sources_str = ", ".join(f"{s.kind}:{s.id}" for s in t.sources)
        deadline_str = str(t.deadline) if t.deadline else "unknown"
        compact_rows.append(
            f"[{t.task_id}] {t.title} | course: {t.course or '?'} | "
            f"deadline: {deadline_str} | type: {t.task_type} | sources: {sources_str}"
        )

    compact_list = "\n".join(compact_rows)
    prompt = (
        "Below is a compact list of academic tasks extracted from emails and the LMS.\n"
        "Find tasks that are the SAME deliverable described more than once.\n\n"
        "Rules:\n"
        "- Same course + same deliverable with different wording = same group.\n"
        "- Different numbered parts (Lab 4 vs Lab 5) = DIFFERENT tasks. Do NOT group them.\n"
        "- When unsure, do NOT group. Lower the confidence instead.\n"
        "- Each group must contain at least 2 task IDs.\n\n"
        "Return groups of task IDs with merged_title, confidence (0-1) and reason.\n\n"
        f"Task list:\n{compact_list}"
    )

    llm = _get_dedup_llm()
    structured_llm = llm.with_structured_output(DuplicateResult)

    try:
        result: DuplicateResult = structured_llm.invoke([HumanMessage(content=prompt)])
    except Exception as exc:
        warnings.append(f"Duplicate checker failed ({type(exc).__name__}), skipping dedup")
        return tasks, []

    # Validate the LLM's answer
    valid_groups, errors = _validate_groups(result.groups, task_ids_set)
    for err in errors:
        warnings.append(f"Dedup validation error: {err}")

    # Perform merges only for groups with confidence >= 0.7
    merged_task_ids: set = set()
    final_groups: List[DuplicateGroup] = []

    for grp in valid_groups:
        if grp.confidence >= 0.7:
            merged_task = _merge_task_group(grp, task_map)
            # Replace first task in group; remove others
            task_map[merged_task.task_id] = merged_task
            for tid in grp.task_ids[1:]:
                merged_task_ids.add(tid)
            final_groups.append(grp)
        else:
            names = " / ".join(task_map[tid].title for tid in grp.task_ids if tid in task_map)
            warnings.append(
                f"Possible duplicate (confidence {grp.confidence:.2f}): {names}"
            )

    deduplicated = [t for tid, t in task_map.items() if tid not in merged_task_ids]
    return deduplicated, final_groups
