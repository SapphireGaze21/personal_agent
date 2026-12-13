"""
LangGraph graph definition — wires all nodes together.

Graph structure:
    START → router ──("plan")──► ingest → orchestrator_llm ⇄ policy_gate ⇄ dispatch
                                             │ (done)
                                             ▼
                                     confirm_conflicts
                                             │
                                             ▼
                                          planner
                                             │
                                             ▼
                                         validator
                                             │
                                             ▼
                                          output → END
"""

from langgraph.graph import StateGraph, START, END

from agent.state import AgentState
from agent.nodes.router import router
from agent.nodes.ingest import ingest
from agent.nodes.orchestrator import (
    orchestrator_llm,
    policy_gate,
    dispatch,
    route_after_orchestrator,
    route_after_policy_gate,
    route_after_dispatch,
)
from agent.nodes.confirm_conflicts import confirm_conflicts
from agent.nodes.planner import planner
from agent.nodes.validator import route_after_validation, validator
from agent.nodes.output_formatter import output_formatter


def route_from_router(state: dict) -> str:
    """Route student requests to either the planning pipeline or terminal response."""
    route = state.get("route", "plan")
    if route == "plan":
        return "ingest"
    return "output"


def build_graph(checkpointer=None):
    """Build and compile the LangGraph agent graph."""
    graph = StateGraph(AgentState)

    # ── 1. Register all nodes ──────────────────────────────────
    graph.add_node("router", router)
    graph.add_node("ingest", ingest)
    graph.add_node("orchestrator_llm", orchestrator_llm)
    graph.add_node("policy_gate", policy_gate)
    graph.add_node("dispatch", dispatch)
    graph.add_node("confirm_conflicts", confirm_conflicts)
    graph.add_node("planner", planner)
    graph.add_node("validator", validator)
    graph.add_node("output", output_formatter)

    # ── 2. Wire edges ──────────────────────────────────────────
    # Entry point to router
    graph.add_edge(START, "router")

    # Router branch
    graph.add_conditional_edges(
        "router",
        route_from_router,
        {
            "ingest": "ingest",
            "output": "output",
        },
    )

    # Ingest directly transitions to orchestrator loop
    graph.add_edge("ingest", "orchestrator_llm")

    # Orchestrator tool-calling loop
    graph.add_conditional_edges(
        "orchestrator_llm",
        route_after_orchestrator,
        {
            "policy_gate": "policy_gate",
            "confirm_conflicts": "confirm_conflicts",
        },
    )

    graph.add_conditional_edges(
        "policy_gate",
        route_after_policy_gate,
        {
            "dispatch": "dispatch",
            "orchestrator_llm": "orchestrator_llm",
            "confirm_conflicts": "confirm_conflicts",
        },
    )

    graph.add_conditional_edges(
        "dispatch",
        route_after_dispatch,
        {
            "orchestrator_llm": "orchestrator_llm",
            "confirm_conflicts": "confirm_conflicts",
        },
    )

    # Conflict confirmation leads to planning pipeline
    graph.add_edge("confirm_conflicts", "planner")
    graph.add_edge("planner", "validator")
    graph.add_conditional_edges("validator", route_after_validation, {"planner": "planner", "output": "output"})
    graph.add_edge("output", END)

    return graph.compile(checkpointer=checkpointer)
