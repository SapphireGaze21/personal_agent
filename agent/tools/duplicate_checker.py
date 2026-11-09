"""
Duplicate Checker tool — detects tasks that are the same deliverable.

Milestone: M2 stub / M4 full implementation

The LLM reads the entire task list and groups tasks it considers the same
deliverable. Python only validates the groups and performs the mechanical merge.

Conservative merge: threshold >= 0.7, never merge when unsure.
"""

from __future__ import annotations
import os
from typing import Dict, List, Set, Tuple
from langchain_groq import ChatGroq
from langchain_core.messages import HumanMessage

import config
from ..models import Task, DuplicateGroup, DuplicateResult

MERGE_CONFIDENCE = 0.7


def _api_key() -> str:
    return config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")


def _get_dedup_llm() -> ChatGroq:
    return ChatGroq(
        model=config.DEDUP_MODEL,
        temperature=0.0,
        max_tokens=2048,
        groq_api_key=_api_key() or "mock_key",
    )


def _build_prompt(tasks: List[Task]) -> str:
    """Compact one-line-per-task list (no full bodies) plus the grouping rules."""
    rows = [
        f"[{t.task_id}] {t.title} | course: {t.course or '?'} | "
        f"deadline: {t.deadline or 'unknown'} | type: {t.task_type} | "
        f"sources: {', '.join(f'{s.kind}:{s.id}' for s in t.sources)}"
        for t in tasks
    ]
    return (
        "Below is a compact list of academic tasks extracted from emails and the LMS.\n"
        "Find tasks that are the SAME deliverable described more than once.\n\n"
        "Rules:\n"
        "- Same course + same deliverable with different wording = same group.\n"
        "- Different numbered parts (Lab 4 vs Lab 5) = DIFFERENT tasks. Do NOT group them.\n"
        "- When unsure, do NOT group. Lower the confidence instead.\n"
        "Return groups of task IDs with merged_title, confidence (0-1) and reason.\n\n"
        "Task list:\n" + "\n".join(rows)
    )

#task_ids contains all IDs from the original input tasks.
def _validate_groups(groups: List[DuplicateGroup], task_ids: Set[str]) -> Tuple[List[DuplicateGroup], List[str]]:
    """Validate LLM-returned duplicate groups.

    A group is rejected if it names an unknown id, reuses an id already claimed
    by an earlier accepted group, or has fewer than 2 distinct ids.

    Returns:
        (valid_groups, error_messages)
    """
    errors: List[str] = []
    seen_ids: Set[str] = set()
    valid: List[DuplicateGroup] = []

    for grp in groups:
        grp_errors = []
        for tid in grp.task_ids:
            if tid not in task_ids:
                grp_errors.append(f"Unknown task_id '{tid}' in group")
            if tid in seen_ids:
                grp_errors.append(f"task_id '{tid}' appears in multiple groups")
        if len(set(grp.task_ids)) < 2:
            grp_errors.append(f"Group '{grp.merged_title}' has fewer than 2 task ids")

        if grp_errors:
            errors.extend(grp_errors)
        else:
            valid.append(grp)
            seen_ids.update(grp.task_ids)

    return valid, errors


def _merge_task_group(group: DuplicateGroup, task_map: Dict[str, Task]) -> Task:
    """Mechanically merge tasks identified as duplicates.

    The first task is the base and keeps its id and fields. The LLM supplies the
    title; Python unions sources and deadline claims and propagates low trust.
    Deadline resolution happens later in conflict_resolver.
    """
    #looks up each task ID in the group and collects the corresponding Task objects.
    members = [task_map[tid] for tid in group.task_ids]
    
    # Dicts keep first-seen order; the key drops repeats (traceability stays intact).
    sources = {f"{s.kind}:{s.id}": s for t in members for s in t.sources}
    claims = {
        f"{c.source.kind}:{c.source.id}:{c.value}": c
        for t in members for c in t.deadline_claims
    }

    return members[0].model_copy(update={
        "title": group.merged_title,
        "deadline_claims": list(claims.values()),
        "sources": list(sources.values()),
        "trust": "low" if any(t.trust == "low" for t in members) else "normal",
    })
    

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
    if not config.DUPLICATE_CHECK_ENABLED or len(tasks) < 2 or not _api_key():
        return tasks, []

    structured_llm = _get_dedup_llm().with_structured_output(DuplicateResult)

    # try:
    result: DuplicateResult = structured_llm.invoke([HumanMessage(content=_build_prompt(tasks))])
    # except Exception as exc:
    #     warnings.append(f"Duplicate checker failed ({type(exc).__name__}), skipping dedup")
    #     return tasks, []

    task_map = {t.task_id: t for t in tasks}
    valid_groups, errors = _validate_groups(result.groups, set(task_map))
    warnings.extend(f"Dedup validation error: {err}" for err in errors)

    merged: Dict[str, Task] = {}   # base task_id -> merged task
    absorbed: Set[str] = set()     # ids folded into a base task
    final_groups: List[DuplicateGroup] = []

    for grp in valid_groups:
        if grp.confidence >= MERGE_CONFIDENCE:
            merged[grp.task_ids[0]] = _merge_task_group(grp, task_map)
            absorbed.update(grp.task_ids[1:])
            final_groups.append(grp)
        else:
            names = " / ".join(task_map[tid].title for tid in grp.task_ids)
            warnings.append(f"Possible duplicate (confidence {grp.confidence:.2f}): {names}")

    deduplicated = [merged.get(t.task_id, t) for t in tasks if t.task_id not in absorbed]
    return deduplicated, final_groups
