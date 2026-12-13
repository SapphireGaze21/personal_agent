"""Read the optional local study preferences for a planning run."""

import json

import config
from agent.models import PlanningPreferences
from agent.trace import emit_event, event_span, fingerprint


def load_preferences() -> PlanningPreferences:
    defaults = PlanningPreferences(
        study_day_start=config.STUDY_DAY_START, study_day_end=config.STUDY_DAY_END,
        max_study_hours_per_day=config.MAX_STUDY_HOURS_PER_DAY,
    )
    path = config.BASE_DIR / "state" / "preferences.json"
    with event_span("memory_read", "planner", "Read study preferences", {
        "store": "preferences", "operation": "read",
    }) as detail:
        preferences = defaults
        detail["source"] = "config"
        if path.is_file():
            try:
                overrides = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(overrides, dict):
                    raise ValueError("Expected a JSON object")
                preferences = PlanningPreferences.model_validate({**defaults.model_dump(), **overrides})
                detail["source"] = "file"
            except (OSError, ValueError) as exc:
                emit_event("failure", "planner", "Invalid study preferences", {
                    "class": "source_unavailable", "component": "preferences",
                    "exception_type": type(exc).__name__, "attempt": 1, "max_attempts": 1,
                    "recovered": True, "recovery_action": "use_config_defaults",
                }, status="error")
        detail["result_hash"] = fingerprint(preferences)["sha256"]
        return preferences
