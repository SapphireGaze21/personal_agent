"""
trace.py: the "flight recorder" of the agent.

BIG PICTURE (read this first)
-----------------------------
Every time something important happens (LLM call, tool call, failure, ...) we
write ONE line of JSON to  state/traces/<run_id>.jsonl.  We write it
immediately, so even if the program crashes we still have the story so far.

FLOW OF ONE RUN
---------------
  start_run("plan my week")        -> makes a Tracer, writes 'run_start', returns run_id
      |
  graph runs; each node is wrapped by @traced_node
      |   node looks up the tracer:  get_tracer(state["run_id"])
      |   inside the node:  tracer.emit(...)  writes one event line
      |   or:  with tracer.span(...):  writes one event + measures time
      |                                 + links child events to it
      |
  tracer.close()                   -> writes 'run_end' with counts, closes file

NEW CONCEPTS USED HERE (examples are in the chat message):
  1. threading.Lock        2. ContextVar          3. @contextmanager + yield
  4. decorators + functools.wraps                 5. hashing (sha256)
"""

# ── Block 1: imports ───────────────────────────────────────────
import json, uuid, hashlib, threading, time, traceback, functools
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime ; from zoneinfo import ZoneInfo
import config ; from agent.models import TraceEvent


# ── Block 2: module-level storage ──────────────────────────────
# _current_parent: remembers "which event am I currently inside?"
_current_parent = ContextVar("current_parent", default=None)
# _TRACERS: phonebook  run_id -> Tracer  (state only carries the run_id string,
#   so nodes use this phonebook to find their Tracer)
_TRACERS = {}


# ── Block 3: small helpers ─────────────────────────────────────
def sha256_text(text: str) -> str:
    """Turn any text into a short fingerprint. Same text -> same fingerprint.
    Lets us log 'which email' without storing the email itself."""
    return hashlib.sha256(text.encode()).hexdigest()
    ...


def preview(text: str, n: int = 80) -> str:
    """First n characters of text on one line (for readable summaries)."""
    # TODO: replace newlines with spaces, cut to n chars
    return text.replace("\n", " ")[:n]


def now() -> datetime:
    """Current time WITH timezone (spec: never use naive datetimes)."""
    return datetime.now(ZoneInfo(config.TIMEZONE))
    ...


# ── Block 4: the Tracer class ──────────────────────────────────
class Tracer:
    """One Tracer per run. Owns the output file and the event counter."""

    def __init__(self, run_id: str):
        """Set up: counter at 0, a lock, the folders, and the open file."""
        self.run_id = run_id
        self._seq = 0                       #(counts events 1,2,3...)
        self._lock = threading.Lock()      # (see example 1)
        folder = Path(config.TRACE_DIR) #; create it (and blobs folder)
        folder.mkdir(parents=True, exist_ok=True)   # create the traces folder
        self.blob_dir = folder / run_id / "blobs"    # where big texts are saved
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        #folder/run_id/blobs  -> mkdir(parents=True, exist_ok=True)
        self._file = open(folder / f"{run_id}.jsonl", "a", encoding="utf-8")
        self.counts = {"llm_call":0, "tool_call":0, "blocked":0 ,"failure":0, "retry":0, "fallback":0}
        self._t0 = time.perf_counter()      #(for total run duration)
        ...

    def emit(self, event_type, node, summary, detail=None, status="ok",
             source_refs=None, contains_untrusted=False,
             parent_event_id=None, duration_ms=None) -> str:
        """Write ONE event line to the file and return its event_id.

        Steps inside the lock (so two threads can't mix up numbering):
          1. seq += 1
          2. event_id = f"e_{seq:04d}"
          3. parent = given parent, else _current_parent.get()   (see example 2)
          4. build a TraceEvent(...)  (pydantic checks the fields for you)
          5. write event.model_dump_json() + "\\n"
          6. flush()    <- forces it onto disk NOW (spec rule T7)
          7. update self.counts
        Return event_id so callers can link children to it.
        """
        # Everything that touches the counter or the file stays inside the lock.
        # If two threads emitted at once, one waits here until the other is done,
        # so numbers in the file always go 1, 2, 3 in order.
        with self._lock:
            # 1. next number (self._seq, not a bare `seq`: it lives on the object)
            self._seq += 1
            # 2. readable id: seq 7 -> "e_0007" ( :04d = pad with zeros to 4 digits)
            event_id = f"e_{self._seq:04d}"
            # 3. an explicit parent wins; otherwise use the span we are currently inside
            parent = parent_event_id if parent_event_id else _current_parent.get()

            # 4. build the event. Pydantic checks event_type/status are valid and
            #    dict/list (avoids None where the model expects a dict/list).
            event = TraceEvent(
                event_id=event_id,
                run_id=self.run_id,
                seq=self._seq,
                ts=now(),
                node=node,
                event_type=event_type,
                status=status,
                parent_event_id=parent,
                duration_ms=duration_ms,
                summary=summary,
                detail=detail or {},
                source_refs=source_refs or [],
                contains_untrusted=contains_untrusted,
            )

            # 5. one JSON object per line: the "\n" is what makes it JSONL
            self._file.write(event.model_dump_json() + "\n")
            # 6. flush pushes the line out of Python's buffer to disk right now,
            #    so a crash on the next line still leaves this event in the file
            self._file.flush()

            # 7. keep the tallies that run_end will report
            if event_type in self.counts:
                self.counts[event_type] += 1
            # "blocked" is a status, not an event type, so it is counted separately
            if status == "blocked":
                self.counts["blocked"] += 1

        # return AFTER leaving the lock so callers can link children to this event
        return event_id

    def store_blob(self, text: str) -> str:
        """Save big text (a full prompt, email body) in its own file and return
        its fingerprint. The event stores only the fingerprint + short preview."""
        h = sha256_text(text)
        path = self.blob_dir / f"{h}.txt"
        if not path.exists():                # same text -> same file, so skip rewriting
            path.write_text(text, encoding="utf-8")
        # NOTE: obey config.TRACE_REDACT / TRACE_CAPTURE_FULL_TEXT here later
        ...
        return h

    @contextmanager
    def span(self, event_type, node, summary, detail=None, **kw): 
        """A 'with' block that: times the code inside, makes events written
        inside it children of this span, and turns a crash into a 'failure' event.

        Usage:
            with tracer.span("llm_call", "router", "classify intent") as d:
                ...do work...
                d["tokens"] = 123      # add extra detail while working
        (see example 3 for how yield works)
        """
        t0 = time.perf_counter()
        start_ts = now()
        parent = _current_parent.get()
        # TODO 2: decide the span's event_id up front (children need it NOW,
        #         but the span's own line is written at the END, when duration
        #         is known). Think: how do you reserve an id without breaking seq order?
        with self._lock:
            self._seq += 1
            my_seq = self._seq
            event_id = f"e_{my_seq:04d}"

            token = _current_parent.set(event_id)

        span_detail = dict(detail or {}) #span_detail is a copy of the additional information passed by the caller.
        status = "ok" #we start with ok if any exaception we change
        # TODO 5: try:  yield span_detail
        #         except Exception as exc:
        #             status = "error"
        #             emit a "failure" event (traceback.format_exc() -> store_blob)
        #             raise            <- ALWAYS re-raise, never swallow (rule T5)
        #         finally:
        #             _current_parent.reset(token)
        #             write the span's own event with duration_ms
        try:
            yield span_detail

        except Exception as exc: #when yield moves to the with block if any call raises an exception this will catch
            status = "error"

            tb_text = traceback.format_exc() #Get the traceback.
            ref = self.store_blob(tb_text)#Store the traceback and return fingerprint.

            span_detail["traceback_ref"] = ref

            error_summary = f"{type(exc).__name__}: {exc}" #error name like DIvisionByZero : exception object
            self.emit("failure", node, error_summary, status="error")
            #    (still inside the span, so emit() links it to event_id automatically)

            raise   #tracing system should record errors, not silently handle them , so propagated to caller

        finally: #This block is executed regardless of whether the operation succeeds or fails.
            _current_parent.reset(token)

            duration = int((time.perf_counter() - t0) * 1000)

            # Construct the span's event using the ID reserved at the beginning
            event = TraceEvent(
                event_id=event_id,
                run_id=self.run_id,
                seq=my_seq,
                ts=start_ts,
                node=node,
                event_type=event_type,
                status=status,
                parent_event_id=parent,
                duration_ms=duration,
                summary=summary,
                detail=span_detail,
                source_refs=kw.get("source_refs") or [],
                contains_untrusted=kw.get("contains_untrusted", False),
            )

            #write the event to ther JSONL file
            with self._lock:
                self._file.write(event.model_dump_json() + "\n")
                self._file.flush()

                #Update the event counts
                if event_type in self.counts:
                    self.counts[event_type] += 1


        ...

    def close(self, status: str = "ok"):
        """End of run: write 'run_end' (counts, duration, status), close the file."""
        # TODO: emit("run_end", ...) ; self._file.close() ; _TRACERS.pop(self.run_id, None)
        duration_ms = int((time.perf_counter() - self._t0) * 1000)
        self.emit(
            "run_end", "system", f"run finished with status {status}",
            detail={"counts": self.counts, "duration_ms": duration_ms},
            status=status,
        )
        self._file.close()
        _TRACERS.pop(self.run_id, None)


# ── Block 5: starting a run and finding the tracer ─────────────
def start_run(user_input: str) -> str:
    """Create a Tracer for a new run, register it, write 'run_start', return run_id."""
    run_id = uuid.uuid4().hex[:8] #Generates a unique identifier for this execution.
    tracer = Tracer(run_id)

    # TODO: emit "run_start" with detail:
    #       user_input, a snapshot of config values (models, switches, DATA_MODE...),
    #       sha256 of each file in agent/prompts/

    _TRACERS[run_id] = tracer #register the new trace

    config_snapshot = {}

    sensitive_words = {"KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PRIVATE", "DSN"}

    for name,value in vars(config).items():

        # Only capture uppercase configuration constants
        if name.isupper() and not any(
            word in name for word in sensitive_words
        ):
             # Make sure the value can be serialized into JSON
            try:
                json.dumps(value)
                config_snapshot[name] = value

            except TypeError:
                config_snapshot[name] = str(value)

    # 4. Calculate SHA-256 hashes of all prompt files
    prompt_dir = Path(__file__).resolve().parent / "prompts"

    prompt_hashes = {}

    if prompt_dir.exists():
        for prompt_file in prompt_dir.rglob("*"):
            if prompt_file.is_file():
                # Read the file contents as bytes
                content = prompt_file.read_bytes()

                #Calculate SHA-256 hash
                file_hash = hashlib.sha256(content).hexdigest()

                # Store relative path -> hash
                relative_path = prompt_file.relative_to(
                    prompt_dir
                ).as_posix()

                prompt_hashes[relative_path] = file_hash

    # 5. Emit the run_start event
    tracer.emit(
        event_type="run_start",
        node = "system",
        summary = "Agent execution started",
        detail={
            "user_input":user_input,
            "config_snapshot": config_snapshot,
            "prompt_hashes": prompt_hashes
        }
    )

    #6.Return ther run ID so LangGraph can use it
    return run_id


def get_tracer(run_id: str) -> Tracer:
    """Look up the Tracer for a run_id. Raise a clear error if it isn't there."""
    if run_id not in _TRACERS:
        raise KeyError(f"No tracer for run_id {run_id!r}: was start_run() called?")
    return _TRACERS[run_id]


# ── Block 6: the decorator that wraps every graph node ─────────
def traced_node(name: str): #name receives "router"
    """Put @traced_node("router") above a node function. Then every call to the
    node is automatically recorded, and any crash is recorded too.
    (see example 4: how decorators work)"""
    # Layer 1: traced_node("router") runs first and just remembers `name`.
    #It returns `decorator`, which Python then calls with the node function.
    def decorator(fn): #decorator receives the original router_node function as fn.
        #wrapper is the function that will actually be called by LangGraph.
        @functools.wraps(fn) #preserves the original function's metadata, such as its name and docstring.
        def wrapper(state, *args, **kwargs):
            # Layer 3: this runs EVERY time the graph calls the node.
            tracer = get_tracer(state["run_id"])
            try:
                # 2. open a span: it times the node and makes every event emitted
                #    inside the node a child of this span
                #    "node_span" is a EventType already defined in models.py
                with tracer.span("node_span", name, f"node {name}"):
                    # 3. run the real node and hand its result back to LangGraph
                    return fn(state, *args, **kwargs)

            except Exception:
                # (if it raises: span logs 'failure'; also call tracer.close("error"), re-raise)
                # The span already wrote the 'failure' event on its way out.
                # Here we only finish the run: write run_end with status "error"
                # so a crashed run never disappears without a trace (spec 11.4).
                tracer.close("error")
                # re-raise: never swallow the error, the caller must still see it
                raise
        # return wrapper: without this line the decorated node becomes None!
        return wrapper
    # decorator is returned to Python, which calls decorator(fn) for us
    return decorator
    # LATER: nodes become async; you'll need an async wrapper too
    #        (check inspect.iscoroutinefunction(fn)).
