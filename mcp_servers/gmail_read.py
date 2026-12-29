"""
Gmail Read MCP Server: read-only access to recent inbox emails.

Run by McpProvider as:  python -m mcp_servers.gmail_read   (stdio transport)

Tool:
    list_emails(days=14, max_results=50, timezone="Asia/Kolkata")
        -> {"emails": [{id, subject, sender, date, body}], "more": bool}   (RawEmail field names)

It does not judge relevance: the classify_emails LLM tool decides what is academic.

Hard limits: gmail.readonly scope, inbox only, HTML stripped, body cut to MAX_BODY_CHARS. No send/delete/modify tools exist.
Privacy: the start of every email returned here is sent to the LLM provider.
"""

import base64
import html
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.google_auth import load_credentials

MAX_BODY_CHARS = 4000
MAX_RESULTS_CAP = 50

mcp = MCPServer("gmail-read")


def _decode(data: str) -> str:
    """Gmail bodies are base64url without padding."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _find_part(payload: dict, mime_type: str) -> str | None:
    """Depth-first search of a MIME tree for the first part of one type."""
    if payload.get("mimeType") == mime_type and payload.get("body", {}).get("data"):
        return _decode(payload["body"]["data"])
    for part in payload.get("parts", []):
        found = _find_part(part, mime_type)
        if found is not None:
            return found
    return None


def strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return html.unescape(text)


def extract_body(payload: dict) -> str:
    """Plain-text body of a Gmail message: text/plain if present, else stripped HTML."""
    text = _find_part(payload, "text/plain")
    if text is None:
        text = strip_html(_find_part(payload, "text/html") or "")
    return re.sub(r"\s+", " ", text).strip()[:MAX_BODY_CHARS]


def to_raw_email(msg: dict, timezone: str = "Asia/Kolkata") -> dict:
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    received = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, ZoneInfo(timezone))
    return {
        "id": f"gmail_{msg['id']}",
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "date": received.strftime("%Y-%m-%d %H:%M"),
        "body": extract_body(msg["payload"]),
    }


@mcp.tool()
def list_emails(days: int = 14, max_results: int = MAX_RESULTS_CAP,
                timezone: str = "Asia/Kolkata") -> dict:
    """List recent inbox emails, newest first. "more" is true when older ones were left out."""
    from googleapiclient.discovery import build

    try:
        service = build("gmail", "v1", credentials=load_credentials("gmail_read"), cache_discovery=False)
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc

    messages = service.users().messages()
    query = f"in:inbox newer_than:{max(1, days)}d"
    listing = messages.list(userId="me", q=query, maxResults=min(max_results, MAX_RESULTS_CAP)).execute()
    emails = [
        to_raw_email(messages.get(userId="me", id=m["id"], format="full").execute(), timezone)
        for m in listing.get("messages", [])
    ]
    return {"emails": emails, "more": "nextPageToken" in listing}


if __name__ == "__main__":
    mcp.run()  # stdio: never print() in this file
