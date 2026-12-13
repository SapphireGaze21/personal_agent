"""Run the fixture planning demo and write its execution trace."""

import argparse
from inspect import signature
from time import perf_counter

from langchain_core.messages import ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command

import config
from agent.graph import build_graph
from agent.trace import get_tracer, start_run, trace_text

DEMO_INPUT = "Show me what's due and create a study plan"

def log_step(node: str, upd: dict):
    """Print one readable line (or a few) for each node that just finished."""
    if node == "router":
        print(f"[router]        route={upd.get('route')}  "
              f"conf={upd.get('route_confidence')}  ({upd.get('router_reason')})")

    elif node == "ingest":
        print(f"[ingest]        emails={len(upd.get('raw_emails', []))}  "
              f"lms={len(upd.get('raw_lms', []))}  docs={len(upd.get('raw_docs', []))}  "
              f"busy_events={len(upd.get('busy_events', []))}")

    elif node == "orchestrator_llm":
        call = upd.get("pending_tool_call") or {}
        args = call.get("args", {})
        reason = args.get("reason") or args.get("summary") or ""
        print(f"\n[orchestrator]  picks → {call.get('name')}   | why: {reason}")

    elif node == "policy_gate":
        print(f"[policy_gate]   {upd.get('gate_decision')}")

    elif node == "dispatch":
        # The tool's one-line result summary is the ToolMessage dispatch adds
        for m in upd.get("messages", []):
            if isinstance(m, ToolMessage):
                print(f"[dispatch]      {m.content}")

    # Any new warnings from this node (guard hits, blocked calls, dedup notes…)
    for w in upd.get("warnings", []) or []:
        print(f"   ⚠ {w}")


def demo_checkpointer():
    # Older LangGraph releases deserialize state without a configurable allowlist.
    if "allowed_msgpack_modules" not in signature(JsonPlusSerializer).parameters:
        return MemorySaver()

    model_types = (
        "RawEmail", "RawLMSItem", "RawDoc", "CalendarEvent", "EmailVerdict",
        "Task", "SourceRef", "DeadlineClaim", "DuplicateGroup", "ConflictRecord",
        "ScheduleBlock", "Slot", "PlanningPreferences", "ValidationIssue", "ValidationResult",
    )
    serializer = JsonPlusSerializer(
        allowed_msgpack_modules=[("agent.models", name) for name in model_types],
    )
    return MemorySaver(serde=serializer)


def main(user_input: str = DEMO_INPUT):
    print("=" * 62)
    print("Academic Workflow Agent — Demo")
    print(f'Input: "{user_input}"')
    print("=" * 62 + "\n")

    run_id = start_run(user_input)
    tracer = get_tracer(run_id)
    print(f"Trace: {config.TRACE_DIR}/{run_id}.jsonl")
    graph_config = {
        "configurable": {"thread_id": run_id},
        "recursion_limit": max(25, 3 * config.MAX_TOOL_CALLS + 2 * max(1, config.MAX_PLAN_RETRIES) + 10),
    }
    graph_input = {"user_input": user_input, "run_id": run_id, "messages": []}

    try:
        graph = build_graph(checkpointer=demo_checkpointer())
        while True:
            interrupts = ()
            for step in graph.stream(graph_input, config=graph_config, stream_mode="updates"):
                for node, update in step.items():
                    if node == "__interrupt__":
                        interrupts = update
                    else:
                        log_step(node, update or {})
            if not interrupts:
                break

            prompt = interrupts[0].value
            question = prompt["question"]
            requested = tracer.emit("human_interrupt", "confirm_conflicts", "Request deadline confirmation", {
                "task_id": prompt["task_id"], "question": trace_text(question), "outcome": "requested",
            }, status="paused")
            started = perf_counter()
            response = input(f"\n{question}\n> ")
            tracer.emit("human_interrupt", "confirm_conflicts", "Receive deadline confirmation", {
                "task_id": prompt["task_id"], "response": trace_text(response), "outcome": "answered",
            }, parent_event_id=requested, duration_ms=int((perf_counter() - started) * 1000))
            graph_input = Command(resume=response)

        state = graph.get_state(graph_config).values
        print(state.get("plan_output", ""))
    except BaseException as exc:
        # Nodes close their own failed runs. Record failures outside a node here.
        if not tracer.closed:
            tracer.emit("failure", "system", type(exc).__name__, {
                "class": "unexpected_exception", "component": "cli",
                "attempt": 1, "max_attempts": 1, "recovered": False, "recovery_action": "raise",
            }, status="error")
            tracer.close("error")
        raise
    else:
        tracer.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", nargs="?", default=DEMO_INPUT)
    main(parser.parse_args().request)
