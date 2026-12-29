"""
Tests for the MCP layer (servers, McpProvider, ingest in mcp mode).
No Google account needed: Google-facing code is tested through its pure mapping
functions, and the docs server runs in-memory or over real stdio.
"""

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp import Client

import config
from agent.nodes.ingest import ingest
from agent.providers.mcp_provider import McpProvider
from mcp_servers import docs_reader, gmail_read
from mcp_servers.calendar_read import to_busy_event
from mcp_servers.gmail_read import extract_body, to_raw_email


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")  # Gmail omits padding


async def _call(server, tool, args=None):
    async with Client(server) as client:  # in-memory: no subprocess
        return await client.call_tool(tool, args or {})


class TestDocsReaderServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        inbox = Path(self.tmp.name) / "inbox"
        inbox.mkdir()
        (inbox / "syllabus.txt").write_text("DBMS project due 2026-12-20")
        (inbox / ".gitkeep").write_text("")
        (inbox / "photo.png").write_bytes(b"\x89PNG")
        (Path(self.tmp.name) / "secret.txt").write_text("API_KEY=123")
        self.patch = mock.patch.object(docs_reader, "INBOX", inbox.resolve())
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_lists_only_readable_documents(self):
        result = asyncio.run(_call(docs_reader.mcp, "list_documents"))
        self.assertEqual(json.loads(result.content[0].text), {"documents": ["syllabus.txt"]})

    def test_reads_document_text(self):
        result = asyncio.run(_call(docs_reader.mcp, "read_document", {"name": "syllabus.txt"}))
        self.assertIn("due 2026-12-20", json.loads(result.content[0].text)["text"])

    def test_blocks_path_traversal(self):
        result = asyncio.run(_call(docs_reader.mcp, "read_document", {"name": "../secret.txt"}))
        self.assertTrue(result.is_error)
        self.assertIn("outside the inbox", result.content[0].text)
        self.assertNotIn("API_KEY", result.content[0].text)

    def test_rejects_unsupported_file_type(self):
        result = asyncio.run(_call(docs_reader.mcp, "read_document", {"name": "photo.png"}))
        self.assertTrue(result.is_error)


class TestGmailMapping(unittest.TestCase):
    def test_prefers_plain_text_part_in_nested_multipart(self):
        payload = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/html", "body": {"data": _b64("<p>html version</p>")}},
                {"mimeType": "text/plain", "body": {"data": _b64("Lab 4 due  Friday")}},
            ]},
        ]}
        self.assertEqual(extract_body(payload), "Lab 4 due Friday")

    def test_falls_back_to_stripped_html(self):
        payload = {"mimeType": "text/html", "body": {"data": _b64(
            "<style>p{}</style><p>Quiz &amp; viva on <b>Monday</b></p>")}}
        self.assertEqual(extract_body(payload), "Quiz & viva on Monday")

    def test_body_is_truncated(self):
        payload = {"mimeType": "text/plain", "body": {"data": _b64("x" * 10000)}}
        self.assertEqual(len(extract_body(payload)), 4000)

    def test_to_raw_email_uses_headers_and_local_time(self):
        msg = {"id": "abc", "internalDate": "1766390400000", "payload": {  # 2025-12-22 08:00 UTC
            "headers": [{"name": "Subject", "value": "OS assignment"}, {"name": "From", "value": "prof@uni.edu"}],
            "mimeType": "text/plain", "body": {"data": _b64("Due Monday")},
        }}
        email = to_raw_email(msg, "Asia/Kolkata")
        self.assertEqual(email, {"id": "gmail_abc", "subject": "OS assignment", "sender": "prof@uni.edu",
                                 "date": "2025-12-22 13:30", "body": "Due Monday"})

    def test_reads_whole_inbox_and_reports_left_out_emails(self):
        service = mock.MagicMock()
        messages = service.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = {"messages": [{"id": "a"}], "nextPageToken": "t"}
        messages.get.return_value.execute.return_value = {
            "id": "a", "internalDate": "1766390400000", "payload": {"mimeType": "text/plain"}}
        with mock.patch("googleapiclient.discovery.build", return_value=service), \
             mock.patch.object(gmail_read, "load_credentials"):
            data = gmail_read.list_emails(days=14)
        self.assertEqual(messages.list.call_args.kwargs["q"], "in:inbox newer_than:14d")
        self.assertTrue(data["more"])

        provider = McpProvider()
        with mock.patch("agent.providers.mcp_provider.call_tool", return_value=data):
            emails = asyncio.run(provider.get_emails())
        self.assertEqual([e.id for e in emails], ["gmail_a"])
        self.assertIn("Only the newest 1 emails", provider.warnings[0])


class TestCalendarMapping(unittest.TestCase):
    def test_timed_recurring_event_is_busy(self):
        ev = {"id": "cls_20261221T043000Z", "summary": "Operating Systems", "recurringEventId": "cls",
              "start": {"dateTime": "2026-12-21T10:00:00+05:30"}, "end": {"dateTime": "2026-12-21T11:00:00+05:30"}}
        self.assertEqual(to_busy_event("primary", ev), {
            "event_key": "primary|cls_20261221T043000Z", "title": "Operating Systems",
            "start": "2026-12-21T10:00:00+05:30", "end": "2026-12-21T11:00:00+05:30", "recurring": True})

    def test_all_day_free_and_cancelled_events_are_not_busy(self):
        timed = {"start": {"dateTime": "2026-12-21T10:00:00+05:30"}, "end": {"dateTime": "2026-12-21T11:00:00+05:30"}}
        self.assertIsNone(to_busy_event("primary", {"id": "h", "start": {"date": "2026-12-25"}, "end": {"date": "2026-12-26"}}))
        self.assertIsNone(to_busy_event("primary", {"id": "f", "transparency": "transparent", **timed}))
        self.assertIsNone(to_busy_event("primary", {"id": "c", "status": "cancelled", **timed}))


class TestMcpProvider(unittest.TestCase):
    def test_documents_over_real_stdio(self):
        # Spawns `python -m mcp_servers.docs_reader` and talks to it over stdin/stdout.
        docs = asyncio.run(McpProvider().get_documents())
        expected = sorted(p.name for p in docs_reader.INBOX.iterdir() if p.suffix in docs_reader.ALLOWED_SUFFIXES)
        self.assertEqual([d.filename for d in docs], expected)


class TestIngestMcpMode(unittest.TestCase):
    def test_failed_source_is_marked_unavailable_and_run_continues(self):
        crash = ExceptionGroup("task group", [ConnectionError("gmail server exited")])
        with mock.patch.object(config, "DATA_MODE", "mcp"), \
             mock.patch.object(McpProvider, "get_emails", side_effect=crash), \
             mock.patch.object(McpProvider, "get_documents", return_value=[]), \
             mock.patch.object(McpProvider, "get_busy_events", return_value=[]):
            update = ingest({})
        self.assertEqual(update["source_status"]["emails"], "unavailable")
        self.assertEqual(update["raw_emails"], [])
        self.assertTrue(any("emails unavailable (ConnectionError: gmail server exited)" in w
                            for w in update["warnings"]))
        self.assertIn("McpProvider", " ".join(update["messages"]))


if __name__ == "__main__":
    unittest.main()
