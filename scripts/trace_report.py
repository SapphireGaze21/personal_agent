"""Inspect JSONL execution traces from the academic workflow agent."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from uuid import UUID
import sys

# Support both "python scripts/trace_report.py" and "python -m scripts.trace_report".
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config


def load_events(run: str) -> list[dict]:
    path = Path(run)
    if path.suffix != ".jsonl":
        # Accept current UUIDs and short IDs saved by the original recorder.
        if len(run) == 8 and all(char in "0123456789abcdef" for char in run):
            run_id = run
        else:
            run_id = UUID(run).hex
        path = Path(config.TRACE_DIR) / f"{run_id}.jsonl"
    with path.open(encoding="utf-8") as trace_file:
        return [json.loads(line) for line in trace_file if line.strip()]


def timeline(events: list[dict]) -> None:
    children = defaultdict(list)
    ids = {event["event_id"] for event in events}
    for event in events:
        parent = event.get("parent_event_id")
        children[parent if parent in ids else None].append(event)

    def show(parent, depth):
        for event in children[parent]:
            print(f"{'  ' * depth}[{event['seq']}] {event['node']} / {event['event_type']} "
                  f"({event['status']}) {event['summary']}")
            show(event["event_id"], depth + 1)

    show(None, 0)


def summary(events: list[dict]) -> dict:
    end = next((event for event in reversed(events) if event["event_type"] == "run_end"), None)
    counts = dict(Counter(event["event_type"] for event in events))
    counts["blocked"] = sum(event["status"] == "blocked" for event in events)
    failures = Counter(
        event["detail"].get("class", "unknown")
        for event in events if event["event_type"] == "failure"
    )
    return {
        "status": end["status"] if end else "incomplete",
        "counts": counts,
        "failures_by_class": dict(failures),
        "duration_ms": end["detail"].get("duration_ms") if end else None,
        "tokens": end["detail"].get("tokens") if end else None,
    }


def untrusted(events: list[dict]) -> list[dict]:
    by_parent = defaultdict(list)
    by_id = {event["event_id"]: event for event in events}
    for event in events:
        by_parent[event.get("parent_event_id")].append(event)

    calls = []
    for event in events:
        if event["event_type"] != "llm_call" or not event["contains_untrusted"]:
            continue
        parent = by_id.get(event.get("parent_event_id"), {})
        related = by_parent[parent.get("parent_event_id")] if parent else []
        calls.append({
            "seq": event["seq"], "node": event["node"], "status": event["status"],
            "untrusted_ids": event["detail"].get("context_manifest", {}).get("untrusted_ids", []),
            "related_events": [
                {"seq": item["seq"], "type": item["event_type"], "summary": item["summary"]}
                for item in related
                if item["seq"] > event["seq"] and item["event_type"] != "span_start"
            ],
        })
    return calls


def explain(events: list[dict], block_number: int) -> dict:
    plan = next((event for event in reversed(events) if event["event_type"] == "plan_proposed"), None)
    blocks = plan["detail"].get("blocks", []) if plan else []
    if not 1 <= block_number <= len(blocks):
        raise ValueError(f"Block {block_number} is unavailable in this trace ({len(blocks)} recorded).")
    block = blocks[block_number - 1]
    task_id = block["task_id"]
    source_ids = {source["id"] for source in block["sources"]}
    attempts = []
    for event in events:
        if event["event_type"] != "llm_call" or event["seq"] >= plan["seq"]:
            continue
        manifest = event["detail"].get("context_manifest", {})
        seen_sources = set(manifest.get("emails", []) + manifest.get("lms_items", []) + manifest.get("docs", []))
        if task_id in manifest.get("tasks", []) or source_ids & seen_sources:
            attempts.append({"seq": event["seq"], "role": event["node"], "context_manifest": manifest})
    return {
        "block": block,
        "plan": {"seq": plan["seq"], "source": plan["detail"]["source"], "attempt": plan["detail"]["attempt"]},
        "model_context": attempts,
        "validation": [event["detail"] for event in events
                       if event["event_type"] == "validation" and event["seq"] > plan["seq"]],
    }


def diff(first: list[dict], second: list[dict]) -> dict:
    first_summary, second_summary = summary(first), summary(second)
    counts_a, counts_b = first_summary["counts"], second_summary["counts"]
    config_a = first[0]["detail"].get("config_snapshot", {}) if first else {}
    config_b = second[0]["detail"].get("config_snapshot", {}) if second else {}
    return {
        "status": [first_summary["status"], second_summary["status"]],
        "count_delta": {
            key: counts_b.get(key, 0) - counts_a.get(key, 0)
            for key in sorted(counts_a.keys() | counts_b.keys())
            if counts_a.get(key, 0) != counts_b.get(key, 0)
        },
        "config_changes": {
            key: [config_a.get(key), config_b.get(key)]
            for key in sorted(config_a.keys() | config_b.keys())
            if config_a.get(key) != config_b.get(key)
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command in ("timeline", "summary", "untrusted", "diff", "explain"):
        command_parser = subcommands.add_parser(command)
        command_parser.add_argument("run", help="Run ID or JSONL path")
        if command == "diff":
            command_parser.add_argument("second_run", help="Run ID or JSONL path")
        if command == "explain":
            command_parser.add_argument("--block", required=True, type=int, help="1-based schedule block number")
    args = parser.parse_args()
    try:
        events = load_events(args.run)
        if args.command == "timeline":
            timeline(events)
            return
        if args.command == "diff":
            result = diff(events, load_events(args.second_run))
        elif args.command == "explain":
            result = explain(events, args.block)
        else:
            result = {"summary": summary, "untrusted": untrusted}[args.command](events)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
