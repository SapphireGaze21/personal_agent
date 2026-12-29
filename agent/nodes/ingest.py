"""
Ingest node — fetches raw data through DataProvider and runs safety guard scans.

Milestone: M0 / M2

Reads emails, LMS announcements, documents, and calendar events.
Runs guard.scan_for_injection() on every ingested item to detect indirect prompt injections.
"""

from __future__ import annotations
import asyncio
from datetime import timedelta
from typing import List

import config
from ..calendar.planning import planning_time
from ..providers.file_provider import FileProvider
from ..providers.mcp_provider import McpProvider
from ..safety.guard import scan_for_injection
from ..trace import emit_event, event_span, traced_node


def _failure_reason(exc: BaseException) -> str:
    """Readable cause of a failed source; MCP/anyio errors arrive wrapped in an ExceptionGroup."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"[:200]


def _run_async(coro):
    """Safely run an async coroutine in sync execution contexts."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import nest_asyncio
    nest_asyncio.apply()
    return loop.run_until_complete(coro)


@traced_node("ingest")
def ingest(state: dict) -> dict:
    """Ingest raw data sources via DataProvider and scan for injection patterns.

    Populates:
        - raw_emails: List[RawEmail]
        - raw_lms: List[RawLMSItem]
        - raw_docs: List[RawDoc]
        - busy_events: List[CalendarEvent]
        - source_status: Dict[str, str]
        - warnings: List[str] if injection patterns are detected
        - messages: List of progress logs
    """
    provider = McpProvider() if config.DATA_MODE == "mcp" else FileProvider()
    provider_name = type(provider).__name__
    planning_at = planning_time(state)
    unavailable = {}

    # 1. Fetch raw items asynchronously
    async def _fetch_all():
        today = planning_at.date()
        horizon = today + timedelta(days=config.PLANNING_HORIZON_DAYS)

        sources = (
            ("emails", provider.get_emails, (), {"days": config.PLANNING_HORIZON_DAYS}),
            ("lms", provider.get_lms_items, (), {}),
            ("docs", provider.get_documents, (), {}),
            ("calendar", provider.get_busy_events, (today, horizon), {}),
        )
        items = []
        for source, fetch, args, kwargs in sources:
            try:
                with event_span("ingest_source", "ingest", f"Read {source}", {
                    "source": source, "provider": provider_name,
                }, log_failure=False) as detail:
                    result = await fetch(*args, **kwargs)
                    detail.update(item_count=len(result), source_status="ok" if result else "empty")
            # Broad on purpose: a crashed MCP server surfaces as ExceptionGroup/MCPError/McpToolError.
            # The failure is traced and the run continues with the other sources (RT12).
            except Exception as exc:
                unavailable[source] = _failure_reason(exc)
                emit_event("failure", "ingest", f"Unable to read {source}", {
                    "class": "source_unavailable", "source": source,
                    "exception_type": type(exc).__name__, "message": unavailable[source],
                    "attempt": 1, "max_attempts": 1,
                    "recovered": True, "recovery_action": "continue_with_other_sources",
                }, status="error")
                result = []
            items.append(result)
        return items

    emails, lms_items, docs, busy_events = _run_async(_fetch_all())

    # FIX 2: start EMPTY — `warnings` has a reducer (old + new), so return only new ones.
    warnings: List[str] = list(getattr(provider, "warnings", []))
    messages: List[str] = []

    # 2. Run guard scan on emails
    flagged_emails = 0
    flagged_emails_items = []
    for e in emails:
        text = f"{e.subject}\n{e.body}"
        suspected, patterns = scan_for_injection(text)
        if suspected:
            flagged_emails += 1
            flagged_emails_items.append({"id": e.id, "patterns": patterns})
            warnings.append(
                f"[Guard] Injection pattern detected in email '{e.id}' ({e.subject}): {patterns}"
            )

    # 3. Run guard scan on LMS items
    flagged_lms = 0
    flagged_lms_items = []
    for item in lms_items:
        text = f"{item.title}\n{item.content}"
        suspected, patterns = scan_for_injection(text)
        if suspected:
            flagged_lms += 1
            flagged_lms_items.append({"id": item.id, "patterns": patterns})
            warnings.append(
                f"[Guard] Injection pattern detected in LMS item '{item.id}' ({item.title}): {patterns}"
            )

    # 4. Run guard scan on documents
    flagged_docs = 0
    flagged_docs_items = []
    for doc in docs:
        suspected, patterns = scan_for_injection(doc.content)
        if suspected:
            flagged_docs += 1
            flagged_docs_items.append({"id": doc.id, "patterns": patterns})
            warnings.append(
                f"[Guard] Injection pattern detected in document '{doc.filename}': {patterns}"
            )

    for source, items, flagged in (
        ("emails", emails, flagged_emails_items),
        ("lms", lms_items, flagged_lms_items),
        ("docs", docs, flagged_docs_items),
    ):
        emit_event("guard_scan", "ingest", f"Scan {source}", {
            "source": source, "enabled": config.GUARD_ENABLED,
            "scanned": len(items) if config.GUARD_ENABLED else 0, "flagged": flagged,
        }, contains_untrusted=bool(flagged))

    source_status = {
        "emails": "ok" if emails else "empty",
        "lms": "ok" if lms_items else "empty",
        "docs": "ok" if docs else "empty",
        "calendar": "ok" if busy_events else "empty",
    }

    for source, reason in unavailable.items():
        source_status[source] = "unavailable"  # exact value: planner and formatter compare it
        warnings.append(f"[Ingest] {source} unavailable ({reason}); planning without it")

    messages.append(f"[Ingest] Loaded {len(emails)} emails from {provider_name} ({flagged_emails} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(lms_items)} LMS items from {provider_name} ({flagged_lms} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(docs)} documents from {provider_name} ({flagged_docs} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(busy_events)} busy calendar events from {provider_name}")

    return {
        "planning_at": planning_at,
        "raw_emails": emails,
        "raw_lms": lms_items,
        "raw_docs": docs,
        "busy_events": busy_events,
        "source_status": source_status,
        "warnings": warnings,
        "messages": messages,
    }
