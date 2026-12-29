"""Centralize provider calls and record each model attempt."""

import json
import os
import time

from groq import APITimeoutError, BadRequestError, RateLimitError
from langchain_groq import ChatGroq
from pydantic import ValidationError

import config
from agent.models import ContextManifest
from agent.trace import capture_output, emit_event, event_span, sha256_text


MAX_RATE_LIMIT_WAIT = 60  # seconds; a longer wait means a daily limit, so fail instead


def _rate_limit_delay(exc, attempt):
    """Seconds the provider asked us to wait, else exponential backoff."""
    seconds = exc.response.headers.get("retry-after", "")
    return int(seconds) if seconds.isdigit() else 2 ** (attempt - 1)


def _get_model(model, max_tokens, timeout):
    return ChatGroq(
        model=model, temperature=0, max_tokens=max_tokens,
        groq_api_key=config.GROQ_API_KEY or os.getenv("GROQ_API_KEY") or "mock_key",
        request_timeout=timeout, max_retries=0,
    )


def traced_llm_call(role, prompt_id, messages, schema=None, context_manifest=None, *,
                    tools=None, require_tool_call=False):
    """Invoke the model with a schema or tool menu, and retry transient limits."""
    models = {
        "router": (config.ROUTER_MODEL, 256, 3),
        "orchestrator": (config.ORCH_MODEL, 1024, 3),
        "email_classifier": (config.TOOL_MODEL, 1024, 30),
        "task_extractor": (config.TOOL_MODEL, 2048, 30),
        "duplicate_checker": (config.DEDUP_MODEL, 2048, 30),
        "effort_estimator": (config.TOOL_MODEL, 512, 30),
        "planner": (config.PLANNER_MODEL, 2048, 30),
    }
    model, max_tokens, timeout = models[role]
    manifest = context_manifest or ContextManifest()
    kwargs = {"contains_untrusted": bool(manifest.untrusted_ids)}
    prompt = json.dumps(messages, default=lambda message: message.model_dump(mode="json"))
    max_attempts = 5  # rate-limit waits and malformed answers share this budget
    for attempt in range(1, max_attempts + 1):
        details = {
            "role": role, "model": model, "temperature": 0, "prompt_id": prompt_id,
            "prompt_hash": sha256_text(prompt), "input_size": len(prompt),
            "context_manifest": manifest.model_dump(mode="json"),
            "attempt": attempt, "parsed_ok": False,
        }
        retry = False
        try:
            with event_span("llm_call", role, f"Model attempt {attempt}", details,
                            log_failure=False, **kwargs) as event:
                try:
                    client = _get_model(model, max_tokens, timeout)
                    if schema is not None:
                        response = client.with_structured_output(schema, include_raw=True).invoke(messages)
                        raw = response["raw"]
                        result = response["parsed"]
                        parsing_error = response["parsing_error"]
                    else:
                        runnable = client.bind_tools(tools) if tools else client
                        raw = result = runnable.invoke(messages)
                        parsing_error = None

                    output = capture_output(raw.model_dump_json())
                    event.update(raw_output=output, output_size=output["size"],
                                 tokens=raw.usage_metadata or {})
                    if parsing_error is not None or result is None:
                        event["schema_error"] = type(parsing_error).__name__ if parsing_error else "MissingParsedOutput"
                        raise ValueError("Model response failed schema validation")
                    if require_tool_call and not result.tool_calls:
                        raise ValueError("Model response did not contain a tool call")
                    event["parsed_ok"] = True
                except Exception as exc:
                    rate_limited = isinstance(exc, RateLimitError)
                    # Groq answers 400 "tool_use_failed" when the model itself wrote malformed output
                    malformed = isinstance(exc, BadRequestError) and "tool_use_failed" in str(exc)
                    delay = _rate_limit_delay(exc, attempt) if rate_limited else 0
                    retryable = (rate_limited and delay <= MAX_RATE_LIMIT_WAIT) or malformed or isinstance(
                        exc, (ValidationError, ValueError))
                    retry = retryable and attempt < max_attempts
                    if rate_limited:
                        failure_class = "llm_rate_limit"
                    elif isinstance(exc, APITimeoutError):
                        failure_class = "llm_timeout"
                    elif event.get("schema_error") or isinstance(exc, ValidationError):
                        failure_class = "schema_validation"
                    else:
                        failure_class = "llm_invalid_output" if malformed or isinstance(exc, ValueError) else "llm_request_error"
                    emit_event("failure", role, type(exc).__name__, {
                        "class": failure_class, "component": role, "attempt": attempt,
                        "max_attempts": max_attempts, "recovered": False,
                        "recovery_action": "retry" if retry else "raise",
                    }, status="error", **kwargs)
                    raise
            return result
        except Exception:
            if not retry:
                raise
            emit_event("retry", role, "Retry model call", {
                "attempt": attempt + 1, "max_attempts": max_attempts, "delay_seconds": delay,
            }, **kwargs)
            if delay:
                time.sleep(delay)
