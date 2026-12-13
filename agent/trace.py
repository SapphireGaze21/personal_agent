"""Write one JSONL trace per run, with causal links between events."""

import functools
import hashlib
import json
import subprocess
import threading
import time
import traceback
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from langgraph.errors import GraphInterrupt

import config
from agent.models import TraceEvent


_active_trace = ContextVar("active_trace", default=None)
_current_parent = ContextVar("current_parent", default=None)
_TRACERS = {}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def trace_text(text: str) -> str:
    """Keep free-form values out of redacted traces."""
    return sha256_text(text) if config.TRACE_REDACT else text


def fingerprint(value) -> dict:
    serialized = json.dumps(value, default=lambda obj: (
        obj.model_dump(mode="json") if hasattr(obj, "model_dump") else str(obj)
    ), sort_keys=True)
    return {
        "sha256": sha256_text(serialized),
        "size": len(value) if isinstance(value, (str, list, tuple, dict)) else None,
    }


def now() -> datetime:
    return datetime.now(ZoneInfo(config.TIMEZONE))


class Tracer:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self._seq = 0
        self._lock = threading.RLock()
        folder = Path(config.TRACE_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        self.blob_dir = folder / run_id / "blobs"
        self._file = (folder / f"{run_id}.jsonl").open("a", encoding="utf-8")
        self.counts = dict.fromkeys(
            ("llm_call", "tool_call", "blocked", "failure", "retry", "fallback"), 0
        )
        self.tokens = 0
        self._t0 = time.perf_counter()

    def emit(self, event_type, node, summary, detail=None, status="ok",
             source_refs=None, contains_untrusted=False, parent_event_id=None,
             duration_ms=None) -> str:
        with self._lock:
            self._seq += 1
            event = TraceEvent(
                event_id=f"e_{self._seq:04d}",
                run_id=self.run_id,
                seq=self._seq,
                ts=now(),
                node=node,
                event_type=event_type,
                status=status,
                parent_event_id=parent_event_id or _current_parent.get(),
                duration_ms=duration_ms,
                summary=summary,
                detail=detail or {},
                source_refs=source_refs or [],
                contains_untrusted=contains_untrusted,
            )
            self._file.write(event.model_dump_json() + "\n")
            self._file.flush()
            if event_type in self.counts:
                self.counts[event_type] += 1
            if status == "blocked":
                self.counts["blocked"] += 1
            tokens = event.detail.get("tokens")
            if event_type == "llm_call" and isinstance(tokens, dict):
                self.tokens += tokens.get("total_tokens", 0)
            return event.event_id

    def store_blob(self, text: str) -> str:
        ref = sha256_text(text)
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        (self.blob_dir / f"{ref}.txt").write_text(text, encoding="utf-8")
        return ref

    @contextmanager
    def span(self, event_type, node, summary, detail=None, *, parent_event_id=None,
             contains_untrusted=False, log_failure=True):
        start = time.perf_counter()
        span_detail = dict(detail or {})
        span_id = self.emit(
            "span_start", node, summary, {**span_detail, "span_type": event_type},
            parent_event_id=parent_event_id, contains_untrusted=contains_untrusted,
        )
        token = _current_parent.set(span_id)
        status = "ok"
        try:
            yield span_detail
        except GraphInterrupt:
            status = "paused"
            raise
        except BaseException as exc:
            status = "error"
            if log_failure:
                failure = {
                    "class": "unexpected_exception", "component": node,
                    "exception_type": type(exc).__name__, "attempt": 1,
                    "max_attempts": 1, "recovered": False, "recovery_action": "raise",
                }
                if not config.TRACE_REDACT:
                    failure["message"] = str(exc)
                    if config.TRACE_CAPTURE_FULL_TEXT:
                        failure["traceback_ref"] = self.store_blob(traceback.format_exc())
                self.emit("failure", node, type(exc).__name__, failure, status="error")
            raise
        finally:
            _current_parent.reset(token)
            completion_id = self.emit(
                event_type, node, summary, span_detail, status=status,
                parent_event_id=span_id, contains_untrusted=contains_untrusted,
                duration_ms=int((time.perf_counter() - start) * 1000),
            )
            span_detail["event_id"] = completion_id

    @property
    def closed(self) -> bool:
        return self._file.closed

    def close(self, status: str = "ok"):
        with self._lock:
            if self._file.closed:
                return
            duration_ms = int((time.perf_counter() - self._t0) * 1000)
            self.emit(
                "run_end", "system", f"run finished with status {status}",
                {"counts": self.counts, "duration_ms": duration_ms, "tokens": self.tokens},
                status=status, duration_ms=duration_ms,
            )
            self._file.close()
            _TRACERS.pop(self.run_id, None)


def start_run(user_input: str) -> str:
    run_id = uuid.uuid4().hex
    sensitive_words = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PRIVATE", "DSN")
    snapshot = {
        name: str(value) if isinstance(value, Path) else value
        for name, value in vars(config).items()
        if name.isupper() and not any(word in name for word in sensitive_words)
    }
    prompt_dir = Path(__file__).with_name("prompts")
    prompt_hashes = {
        path.relative_to(prompt_dir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(prompt_dir.rglob("*")) if path.is_file()
    }
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=config.BASE_DIR, capture_output=True,
            text=True, check=False, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        commit = None
    tracer = Tracer(run_id)
    tracer.emit("run_start", "system", "Agent execution started", {
        "user_input": trace_text(user_input), "config_snapshot": snapshot,
        "prompt_hashes": prompt_hashes,
        "git_commit": commit.stdout.strip() if commit and commit.returncode == 0 else None,
    })
    _TRACERS[run_id] = tracer
    return run_id


def get_tracer(run_id: str) -> Tracer:
    return _TRACERS[run_id]


def emit_event(event_type, node, summary, detail=None, **kwargs):
    """Emit from a graph node or tool while allowing standalone calls."""
    tracer = _active_trace.get()
    if tracer is not None:
        return tracer.emit(event_type, node, summary, detail, **kwargs)
    return None


def event_span(event_type, node, summary, detail=None, **kwargs):
    tracer = _active_trace.get()
    if tracer is None:
        return nullcontext(dict(detail or {}))
    return tracer.span(event_type, node, summary, detail, **kwargs)


def capture_output(text: str) -> dict:
    tracer = _active_trace.get()
    result = {"sha256": sha256_text(text), "size": len(text)}
    if tracer is not None and not config.TRACE_REDACT and config.TRACE_CAPTURE_FULL_TEXT:
        result["blob_ref"] = tracer.store_blob(text)
    return result


def traced_node(name: str):
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(state, *args, **kwargs):
            run_id = state.get("run_id")
            if not run_id:
                return fn(state, *args, **kwargs)
            tracer = get_tracer(run_id)
            token = _active_trace.set(tracer)
            try:
                with tracer.span("node_span", name, f"node {name}"):
                    updates = fn(state, *args, **kwargs)
                    for warning in updates.get("warnings", ()):
                        tracer.emit("warning", name, "Warning shown to user", {
                            "message": trace_text(warning),
                        })
                    return updates
            except GraphInterrupt:
                raise
            except BaseException:
                tracer.close("error")
                raise
            finally:
                _active_trace.reset(token)
        return wrapper
    return decorator
