"""
Unit tests for agent/trace.py.

Each test writes its trace files into a temporary folder (pytest's tmp_path),
so nothing touches the real state/traces/ folder.

Run from the project root:
    python -m pytest tests/test_trace.py -v
"""
import json

import pytest

import config
from agent import trace


@pytest.fixture(autouse=True)
def isolated_traces(tmp_path, monkeypatch):
    """Point TRACE_DIR at a temp folder and clear the run registry before/after each test."""
    monkeypatch.setattr(config, "TRACE_DIR", str(tmp_path))
    trace._TRACERS.clear()
    yield tmp_path
    trace._TRACERS.clear()


def read_events(folder, run_id):
    """Read a run's JSONL file back as a list of dicts (one per line)."""
    path = folder / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ── emit ───────────────────────────────────────────────────────

def test_emit_writes_numbered_events(isolated_traces):
    tracer = trace.Tracer("emit01")
    first = tracer.emit("llm_call", "router", "first")
    second = tracer.emit("llm_call", "router", "second")
    tracer.close()

    events = read_events(isolated_traces, "emit01")
    assert first == "e_0001"
    assert second == "e_0002"
    assert events[0]["seq"] == 1
    assert events[0]["parent_event_id"] is None
    assert tracer.counts["llm_call"] == 2


# ── span: success path ─────────────────────────────────────────

def test_span_writes_its_own_line_and_children_point_to_it(isolated_traces):
    tracer = trace.Tracer("span01")
    with tracer.span("llm_call", "router", "classify") as d:
        child_id = tracer.emit("tool_call", "router", "child")
        d["tokens"] = 42
    tracer.close()

    events = read_events(isolated_traces, "span01")
    by_id = {e["event_id"]: e for e in events}

    span_ev = by_id["e_0001"]          # span reserved the first number
    child = by_id[child_id]

    assert child_id == "e_0002"
    assert span_ev["event_type"] == "llm_call"
    assert span_ev["status"] == "ok"
    assert span_ev["detail"] == {"tokens": 42}
    assert span_ev["duration_ms"] >= 0
    assert span_ev["parent_event_id"] is None
    assert child["parent_event_id"] == "e_0001"
    assert tracer.counts["llm_call"] == 1


def test_parent_is_restored_after_span_exits(isolated_traces):
    tracer = trace.Tracer("par01")
    with tracer.span("node_span", "x", "outer"):
        pass
    after_id = tracer.emit("tool_call", "x", "after the span")
    tracer.close()

    events = read_events(isolated_traces, "par01")
    after_ev = next(e for e in events if e["event_id"] == after_id)
    assert after_ev["parent_event_id"] is None


# ── span: failure path ─────────────────────────────────────────

def test_span_failure_logs_failure_event_and_reraises(isolated_traces):
    tracer = trace.Tracer("fail01")
    with pytest.raises(ValueError, match="boom"):
        with tracer.span("llm_call", "router", "classify"):
            raise ValueError("boom")
    tracer.close("error")

    events = read_events(isolated_traces, "fail01")
    span_ev = next(e for e in events if e["event_type"] == "llm_call")
    failure = next(e for e in events if e["event_type"] == "failure")

    assert span_ev["status"] == "error"
    assert failure["status"] == "error"
    assert failure["parent_event_id"] == span_ev["event_id"]
    assert "ValueError: boom" in failure["summary"]
    assert tracer.counts["failure"] == 1

    # the traceback was saved as a blob and referenced from the span's detail
    ref = span_ev["detail"]["traceback_ref"]
    blob = tracer.blob_dir / f"{ref}.txt"
    assert blob.exists()
    assert "ValueError: boom" in blob.read_text(encoding="utf-8")


# ── start_run / close ──────────────────────────────────────────

def test_start_run_writes_run_start_and_close_writes_run_end(isolated_traces):
    run_id = trace.start_run("plan my week")
    trace.get_tracer(run_id).close()

    events = read_events(isolated_traces, run_id)
    assert events[0]["event_type"] == "run_start"
    assert events[0]["detail"]["user_input"] == "plan my week"
    assert "GROQ_API_KEY" not in events[0]["detail"]["config_snapshot"]  # secrets are filtered
    assert events[-1]["event_type"] == "run_end"
    assert run_id not in trace._TRACERS


def test_get_tracer_unknown_run_raises():
    with pytest.raises(KeyError):
        trace.get_tracer("does-not-exist")


# ── traced_node decorator ──────────────────────────────────────

def test_traced_node_success_returns_value_and_logs_node_span(isolated_traces):
    run_id = trace.start_run("hello")

    @trace.traced_node("router")
    def router(state):
        return {"ok": True}

    assert router({"run_id": run_id}) == {"ok": True}
    trace.get_tracer(run_id).close()

    events = read_events(isolated_traces, run_id)
    assert any(e["event_type"] == "node_span" and e["status"] == "ok" for e in events)


def test_traced_node_crash_reraises_and_writes_run_end_error(isolated_traces):
    run_id = trace.start_run("hello")

    @trace.traced_node("router")
    def router(state):
        raise RuntimeError("bad")

    with pytest.raises(RuntimeError, match="bad"):
        router({"run_id": run_id})

    events = read_events(isolated_traces, run_id)
    assert any(e["event_type"] == "node_span" and e["status"] == "error" for e in events)
    assert events[-1]["event_type"] == "run_end"
    assert events[-1]["status"] == "error"
