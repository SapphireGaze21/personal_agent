"""
Effort Estimator tool — predicts hours needed to complete a task.

Milestone: M2 stub / M4 implementation / M7 RAG mode

Three modes controlled by EFFORT_MODE in .env:
  - zero_shot: LLM guesses from task text alone (baseline)
  - rag_llm:   Retrieve 3 similar past tasks from Chroma, give to LLM (M7)
  - knn:       k-NN regression on task features (M7)
"""

from __future__ import annotations
from typing import List, Optional
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

import config
from ..llm import traced_llm_call
from ..trace import emit_event, trace_text
from ..models import ContextManifest, Task


class EffortEstimate(BaseModel):
    effort_hours: float
    reason: str
    confidence: float   # 0 to 1


EFFORT_HOURS_MIN = 0.5
EFFORT_HOURS_MAX = 10.0


def _zero_shot_estimate(task: Task) -> Optional[EffortEstimate]:
    """Estimate effort using the LLM with zero additional context."""
    prompt = (
        "Estimate how many hours this academic task will take to complete.\n"
        f"Task: {task.title}\n"
        f"Type: {task.task_type}\n"
        # `x or "unknown"`: if the field is None or empty, use the fallback text instead
        f"Course: {task.course or 'unknown'}\n"
        f"Notes: {task.notes or 'none'}\n\n"
        f"Return effort_hours (float, between {EFFORT_HOURS_MIN} and {EFFORT_HOURS_MAX}), "
        f"a one-sentence reason, and confidence (0 to 1)."
    )
    try:
        return traced_llm_call(
            "effort_estimator", "effort_estimator", [HumanMessage(content=prompt)],
            EffortEstimate, ContextManifest(
                tasks=[task.task_id], untrusted_ids=[task.task_id] if task.trust == "low" else [],
            ),
        )
    except Exception:
        emit_event("fallback", "effort_estimator", "Leave effort unestimated", {
            "task_id": task.task_id,
        }, status="fallback")
        return None


def _rag_llm_estimate(task: Task) -> Optional[EffortEstimate]:
    """Estimate effort using RAG over past tasks (Milestone M7).

    Until M7 is implemented, falls back to zero_shot.
    """
    # TODO (M7): Retrieve similar past tasks from Chroma and include in the prompt.
    emit_event("fallback", "effort_estimator", "Use zero-shot effort estimation", {
        "task_id": task.task_id, "requested_mode": "rag_llm",
    }, status="fallback")
    return _zero_shot_estimate(task)


def _knn_estimate(task: Task) -> Optional[EffortEstimate]:
    """Estimate effort using k-NN regression over rag/history.csv (Milestone M7).

    Until M7 is implemented, returns None to signal unavailable.
    """
    # TODO (M7): Implement scikit-learn k-NN regressor over task features.
    return None


def estimate_effort(
    tasks: List[Task],
    warnings: List[str],
) -> List[Task]:
    """Estimate effort hours for tasks that don't already have them.

    Args:
        tasks: Task list (tasks with effort_hours already set are skipped).
        warnings: Mutable list to append warnings to.

    Returns:
        Updated task list with effort_hours, effort_reason, effort_confidence filled in.
    """
    api_key = config.GROQ_API_KEY 
    mode = config.EFFORT_MODE

    for task in tasks:
        if task.effort_hours is not None:
            continue  # Already estimated (e.g., LMS provided it)

        estimate: Optional[EffortEstimate] = None

        # knn is the only mode that can be "not ready". If it returns None, we
        # warn and switch this task to zero_shot. Other modes always try the LLM.
        if mode == "knn":
            estimate = _knn_estimate(task)
            if estimate is None:
                warnings.append(f"k-NN mode not yet available for '{task.title}', falling back to zero_shot")
                mode_for_task = "zero_shot"
            else:
                mode_for_task = "knn"
        elif mode == "rag_llm":
            mode_for_task = "rag_llm"
        else:
            mode_for_task = "zero_shot"

        # Only call the LLM if knn didn't already produce an answer.
        # Without an API key we can't call it, so skip this task with a warning.
        if estimate is None:
            if not api_key:
                warnings.append(f"No API key — skipping effort estimation for '{task.title}'")
                continue
            if mode_for_task in ("zero_shot", "rag_llm"):
                # Conditional expression: picks one of two functions in one line
                estimate = (
                    _rag_llm_estimate(task)
                    if mode_for_task == "rag_llm"
                    else _zero_shot_estimate(task)
                )

        if estimate is None:
            warnings.append(f"Effort estimation failed for '{task.title}'")
            continue

        # Sanity-check the returned value
        if not (EFFORT_HOURS_MIN <= estimate.effort_hours <= EFFORT_HOURS_MAX):
            warnings.append(
                f"Effort estimator returned invalid hours ({estimate.effort_hours}) "
                f"for '{task.title}', clamping to range [{EFFORT_HOURS_MIN}, {EFFORT_HOURS_MAX}]"
            )
            # Clamp: min() caps the value at MAX, then max() floors it at MIN.
            # EffortEstimate is a pydantic model and can't be edited in place, so build a new one.
            estimate = EffortEstimate(
                effort_hours=max(EFFORT_HOURS_MIN, min(EFFORT_HOURS_MAX, estimate.effort_hours)),
                reason=estimate.reason,
                confidence=estimate.confidence,
            )

        task.effort_hours = estimate.effort_hours
        task.effort_reason = estimate.reason
        task.effort_confidence = estimate.confidence
        emit_event("effort_estimate", "effort_estimator", "Estimate task effort", {
            "task_id": task.task_id, "mode": mode_for_task,
            "hours": estimate.effort_hours, "confidence": estimate.confidence,
            "reason": trace_text(estimate.reason),
        }, contains_untrusted=task.trust == "low")

    return tasks
