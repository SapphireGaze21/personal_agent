"""
McpProvider: reads real data through the read-only MCP servers.

Same four methods as FileProvider, so ingest and the rest of the graph do not
change. Selected with DATA_MODE=mcp.

    get_emails        -> gmail_read.list_emails       (recent inbox; the LLM classifies them later)
    get_busy_events   -> calendar_read.list_events    (Study Plan calendar excluded)
    get_documents     -> docs_reader.list_documents + read_document
    get_lms_items     -> []  (Moodle has no API; LMS text arrives as inbox documents)

Uses the plain MCP client, not langchain-mcp-adapters: no LLM is ever given these
tools. Only ingest calls them, and LLMs see the results as untrusted data.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import List
from zoneinfo import ZoneInfo

from mcp import Client
from mcp.client.stdio import StdioServerParameters

import config
from ..models import RawEmail, RawLMSItem, RawDoc, CalendarEvent
from ..trace import event_span

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class McpToolError(RuntimeError):
    """An MCP tool reported an error (bad token, Google API failure, blocked path ...)."""


async def call_tool(server: str, tool: str, args: dict | None = None) -> dict:
    """Start one MCP server over stdio, call one tool, return its JSON result."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", f"mcp_servers.{server}"],
        cwd=str(BASE_DIR),  # so "mcp_servers" is importable inside the server process
    )
    with event_span("mcp_call", "ingest", f"{server}.{tool}", {
        "server": server, "tool": tool, "arg_keys": sorted(args or {}),
    }, log_failure=False) as detail:
        # shortcut: one server process per call (~1 s each); keep sessions open if calls grow
        async with Client(params) as client:
            result = await client.call_tool(tool, args or {})
        if result.is_error:
            raise McpToolError(f"{server}.{tool}: {result.content[0].text}")
        data = json.loads(result.content[0].text)
        detail.update(result_keys=sorted(data))
        return data


class McpProvider:
    """DataProvider backed by the MCP servers in mcp_servers/."""

    def __init__(self):
        self.warnings: List[str] = []  # ingest shows these to the user

    async def get_emails(self, days: int = 14) -> List[RawEmail]:
        data = await call_tool("gmail_read", "list_emails", {
            "days": days, "timezone": config.TIMEZONE,
        })
        if data["more"]:
            self.warnings.append(
                f"[Ingest] Only the newest {len(data['emails'])} emails of the last {days} days were read")
        return [RawEmail(**email) for email in data["emails"]]

    async def get_lms_items(self) -> List[RawLMSItem]:
        return []

    async def get_documents(self) -> List[RawDoc]:
        names = (await call_tool("docs_reader", "list_documents"))["documents"]
        docs = []
        for name in names:
            data = await call_tool("docs_reader", "read_document", {"name": name})
            docs.append(RawDoc(id=Path(name).stem, filename=name, content=data["text"]))
        return docs

    async def get_busy_events(self, start: date, end: date) -> List[CalendarEvent]:
        zone = ZoneInfo(config.TIMEZONE)
        window_start = datetime.combine(start, time.min, zone)
        window_end = datetime.combine(end + timedelta(days=1), time.min, zone)  # end date is inclusive
        calendar_ids = [c for c in config.CALENDAR_IDS if c != config.STUDY_CALENDAR_ID]
        data = await call_tool("calendar_read", "list_events", {
            "start": window_start.isoformat(), "end": window_end.isoformat(),
            "calendar_ids": calendar_ids,
        })
        return [CalendarEvent(**event) for event in data["events"]]
