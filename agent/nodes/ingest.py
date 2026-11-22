"""
Ingest node — fetches raw data through DataProvider and runs safety guard scans.

Milestone: M0 / M2

Reads emails, LMS announcements, documents, and calendar events.
Runs guard.scan_for_injection() on every ingested item to detect indirect prompt injections.
"""

from __future__ import annotations
import asyncio
from typing import List, Dict, Any
from pathlib import Path

import config
from ..models import RawEmail, RawLMSItem, RawDoc, CalendarEvent
from ..providers.file_provider import FileProvider
from ..safety.guard import scan_for_injection


def _run_async(coro):
    """Safely run an async coroutine in sync execution contexts."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import nest_asyncio
    nest_asyncio.apply()
    return loop.run_until_complete(coro)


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
    provider = FileProvider()

    # 1. Fetch raw items asynchronously
    async def _fetch_all():
        from datetime import date, timedelta
        today = date(2026, 10, 6)
        horizon = today + timedelta(days=config.PLANNING_HORIZON_DAYS)

        emails = await provider.get_emails(days=config.PLANNING_HORIZON_DAYS)
        lms_items = await provider.get_lms_items()
        docs = await provider.get_documents()
        busy = await provider.get_busy_events(today, horizon)
        return emails, lms_items, docs, busy

    emails, lms_items, docs, busy_events = _run_async(_fetch_all())

    # FIX 2: start EMPTY — `warnings` has a reducer (old + new), so return only new ones.
    warnings: List[str] = []
    messages: List[str] = []

    # 2. Run guard scan on emails
    flagged_emails = 0
    for e in emails:
        text = f"{e.subject}\n{e.body}"
        suspected, patterns = scan_for_injection(text)
        if suspected:
            flagged_emails += 1
            warnings.append(
                f"[Guard] Injection pattern detected in email '{e.id}' ({e.subject}): {patterns}"
            )

    # 3. Run guard scan on LMS items
    flagged_lms = 0
    for item in lms_items:
        text = f"{item.title}\n{item.content}"
        suspected, patterns = scan_for_injection(text)
        if suspected:
            flagged_lms += 1
            warnings.append(
                f"[Guard] Injection pattern detected in LMS item '{item.id}' ({item.title}): {patterns}"
            )

    # 4. Run guard scan on documents
    flagged_docs = 0
    for doc in docs:
        suspected, patterns = scan_for_injection(doc.content)
        if suspected:
            flagged_docs += 1
            warnings.append(
                f"[Guard] Injection pattern detected in document '{doc.filename}': {patterns}"
            )

    source_status = {
        "emails": "ok" if emails else "empty",
        "lms": "ok" if lms_items else "empty",
        "docs": "ok" if docs else "empty",
        "calendar": "ok" if busy_events else "empty",
    }

    messages.append(f"[Ingest] Loaded {len(emails)} emails from FileProvider ({flagged_emails} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(lms_items)} LMS items from FileProvider ({flagged_lms} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(docs)} documents from inbox ({flagged_docs} flagged by guard)")
    messages.append(f"[Ingest] Loaded {len(busy_events)} busy calendar events")

    return {
        "raw_emails": emails,
        "raw_lms": lms_items,
        "raw_docs": docs,
        "busy_events": busy_events,
        "source_status": source_status,
        "warnings": warnings,
        "messages": messages,
    }
