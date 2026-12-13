"""
Router node — decides whether the user wants a plan or a command.

Milestone: M2 (Router + Orchestrator Skeleton)

The node:
* Loads the small model defined by ROUTER_MODEL in config.
* Calls the model with structured output schema `RouterDecision`.
* Returns `route` ("plan", "command" or "unclear") and the confidence
  score as part of the updated AgentState.
"""

from __future__ import annotations
import os
from langchain_core.messages import HumanMessage

import config
from ..llm import traced_llm_call
from ..models import RouterDecision
from ..trace import emit_event, trace_text, traced_node


@traced_node("router")
def router(state: dict) -> dict:
    """LangGraph node function.

    Input:  state dict (must contain key `user_input`).
    Output: state dict with updated keys `route`, `route_confidence`, `router_reason`.
    """
    user_input = state.get("user_input", "").strip()
    if not user_input:
        state["route"] = "unclear"
        state["route_confidence"] = 0.0
        state["router_reason"] = "Empty user input"
        return _router_updates(state)  # FIX 2: partial update

    # If no real API key is configured, fallback deterministically
    api_key = config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
    if not api_key:
        emit_event("fallback", "router", "Use keyword routing", {"reason": "missing_api_key"}, status="fallback")
        lower = user_input.lower()
        if any(w in lower for w in ["plan", "due", "schedule", "study"]):
            state["route"] = "plan"
            state["route_confidence"] = 0.95
            state["router_reason"] = "Dev fallback keyword match for plan"
        elif any(w in lower for w in ["cancel", "move", "reschedule", "drop"]):
            state["route"] = "command"
            state["route_confidence"] = 0.95
            state["router_reason"] = "Dev fallback keyword match for command"
        else:
            state["route"] = "unclear"
            state["route_confidence"] = 0.0
            state["router_reason"] = "No GROQ_API_KEY found in environment"
        return _router_updates(state)  # FIX 2: partial update

    try:
        prompt = (
            "Classify the student's message.\n"
            "- plan: wants to see what is due, or wants a study plan or schedule.\n"
            "- command: wants to change something (cancel, move, reschedule).\n"
            "- unclear: cannot tell.\n"
            "Return route, confidence (0 to 1) and a one-line reason.\n\n"
            f"Student message: {user_input}"
        )
        decision = traced_llm_call("router", "router", [HumanMessage(content=prompt)], RouterDecision)

        min_conf = config.ROUTER_MIN_CONFIDENCE
        route = decision.route if decision.confidence >= min_conf else "unclear"

        state["route"] = route
        state["route_confidence"] = decision.confidence
        state["router_reason"] = decision.reason
    except Exception as exc:
        emit_event("fallback", "router", "Use keyword routing", {"reason": type(exc).__name__}, status="fallback")
        # Fallback to keyword matching on network/offline/rate limit/validation error
        lower = user_input.lower()
        if any(w in lower for w in ["plan", "due", "schedule", "study"]):
            state["route"] = "plan"
            state["route_confidence"] = 0.95
            state["router_reason"] = f"Dev fallback on {type(exc).__name__} for plan"
        elif any(w in lower for w in ["cancel", "move", "reschedule", "drop"]):
            state["route"] = "command"
            state["route_confidence"] = 0.95
            state["router_reason"] = f"Dev fallback on {type(exc).__name__} for command"
        else:
            state["route"] = "unclear"
            state["route_confidence"] = 0.0
            state["router_reason"] = f"Router fallback due to: {type(exc).__name__}"

    return _router_updates(state)


def _router_updates(state: dict) -> dict:
    """FIX 2: return only the 3 routing keys (partial update), not the whole state,
    so reducer fields like warnings/trace aren't re-appended."""
    emit_event("route_decision", "router", f"Route to {state['route']}", {
        "route": state["route"], "confidence": state["route_confidence"],
        "reason": trace_text(state["router_reason"]), "threshold": config.ROUTER_MIN_CONFIDENCE,
    })
    return {k: state[k] for k in ("route", "route_confidence", "router_reason")}
