"""
Academic Workflow Agent — Demo Entry Point

Runs the graph on one demo request and shows everything up to the end of the
orchestrator loop (router → ingest → orchestrator ⇄ policy_gate ⇄ dispatch).

We STOP before confirm_conflicts / planner, because:
  * confirm_conflicts pauses for a human (interrupt) — not wired into this demo yet
  * the planner is still the old Phase-0 greedy version
So the output is: live step-by-step log + the orchestrator's final workspace
(tasks, duplicates, conflicts, effort, warnings).
"""

from langchain_core.messages import ToolMessage

from agent.graph import build_graph

DEMO_INPUT = "Show me what's due and create a study plan"

# Keys whose values are appended by a reducer — we accumulate them ourselves.
REDUCER_KEYS = ("messages", "warnings", "trace")


def _get(obj, key, default=None):
    """Read a field from either a Pydantic model or a dict (state holds both)."""
    if hasattr(obj, key):
        return getattr(obj, key)
    if isinstance(obj, dict):
        return obj.get(key, default)
    return default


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


def orchestrator_finished(node: str, upd: dict) -> bool:
    """True once the orchestrator loop is over → stop before confirm_conflicts."""
    if upd.get("orchestrator_done"):                       # dispatch ran "finish" / budget hit
        return True
    if node == "orchestrator_llm" and (upd.get("pending_tool_call") or {}).get("name") == "finish":
        return True                                        # graph routes straight to confirm_conflicts
    if node == "router" and upd.get("route") != "plan":
        return True                                        # not a planning request
    return False


def print_workspace(state: dict):
    """Final summary of what the orchestrator built."""
    tasks = state.get("tasks", []) or []
    print("\n" + "=" * 62)
    print("   ORCHESTRATOR RESULT")
    print("=" * 62)

    print(f"\nTASKS ({len(tasks)}):")
    print("─" * 62)
    for t in sorted(tasks, key=lambda x: str(_get(x, "deadline") or "9999")):
        sources = ", ".join(f"{_get(s, 'kind')}:{_get(s, 'id')}" for s in _get(t, "sources", []) or [])
        effort = _get(t, "effort_hours")
        print(f"  • {_get(t, 'title')}  [{_get(t, 'course') or '?'}]")
        print(f"      type={_get(t, 'task_type')}  deadline={_get(t, 'deadline') or 'none'}  "
              f"effort={effort if effort is not None else '?'}h  sources=[{sources}]")

    groups = state.get("duplicate_groups", []) or []
    print(f"\nDUPLICATES MERGED ({len(groups)}):")
    print("─" * 62)
    for g in groups:
        print(f"  • {_get(g, 'merged_title')}  ← {_get(g, 'task_ids')}  "
              f"(conf {_get(g, 'confidence')})")
        print(f"      {_get(g, 'reason')}")

    conflicts = state.get("conflicts", []) or []
    print(f"\nDEADLINE CONFLICTS ({len(conflicts)})  — awaiting human confirmation:")
    print("─" * 62)
    for c in conflicts:
        claims = ", ".join(
            f"{_get(cl, 'value')} ({_get(_get(cl, 'source'), 'kind')})" for cl in _get(c, "claims", []) or []
        )
        print(f"  • task {_get(c, 'task_id')}: claims [{claims}]")
        print(f"      proposed={_get(c, 'proposed')}  status={_get(c, 'status')}  — {_get(c, 'reason')}")

    warnings = state.get("warnings", []) or []
    print(f"\nWARNINGS ({len(warnings)}):")
    print("─" * 62)
    for w in warnings:
        print(f"  ⚠ {w}")

    print(f"\nTool calls made: {state.get('tool_calls_made', 0)}")
    print("=" * 62 + "\n")


def main():
    print("=" * 62)
    print("Academic Workflow Agent — Demo")
    print(f'Input: "{DEMO_INPUT}"')
    print("=" * 62 + "\n")

    graph = build_graph()

    state: dict = {} #initialising state
    for step in graph.stream({"user_input": DEMO_INPUT, "messages": []}, stream_mode="updates"):
        # graph.stream() executes the graph and produces results progressively as execution happens.
        for node, upd in step.items():
            upd = upd or {}
            log_step(node, upd)

            # Keep our own running copy of the state for the final summary
            for k, v in upd.items():
                if k in REDUCER_KEYS:
                    if k not in state:
                        state[k] = []

                    if v:
                        state[k].extend(v)
                else:
                    state[k] = v

            if orchestrator_finished(node, upd):
                print_workspace(state)
                return   # stop here — skip confirm_conflicts + legacy planner

    # Only reached if the graph ended without the orchestrator finishing
    print_workspace(state)


if __name__ == "__main__":
    main()
