"""
Google Calendar Read MCP Server: read-only access to calendar events.

Run by McpProvider as:  python -m mcp_servers.calendar_read   (stdio transport)

Tools:
    list_calendars()                          -> {"calendars": [{id, name}]}
    list_events(start, end, calendar_ids)     -> {"events": [{event_key, title, start, end, recurring}]}

Hard limits: calendar.readonly scope. Recurring classes are expanded into one
event per occurrence (singleEvents=True). No create/update/delete tools exist.
"""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.google_auth import load_credentials

mcp = MCPServer("calendar-read")


def _service():
    from googleapiclient.discovery import build

    try:
        return build("calendar", "v3", credentials=load_credentials("calendar_read"), cache_discovery=False)
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc


def to_busy_event(calendar_id: str, ev: dict) -> dict | None:
    """Map a Google event to CalendarEvent fields, or None if it does not block time."""
    if ev.get("status") == "cancelled" or ev.get("transparency") == "transparent":
        return None  # deleted, or marked "free" in Google Calendar
    if "dateTime" not in ev.get("start", {}):
        return None  # all-day event (holiday, reminder): not a timed busy block
    return {
        "event_key": f"{calendar_id}|{ev['id']}",  # instance ids already include the date
        "title": ev.get("summary", "(no title)"),
        "start": ev["start"]["dateTime"],          # RFC3339 with offset; free_slots converts
        "end": ev["end"]["dateTime"],
        "recurring": "recurringEventId" in ev,
    }


@mcp.tool()
def list_calendars() -> dict:
    """List the calendars this account can read."""
    items = _service().calendarList().list().execute().get("items", [])
    return {"calendars": [{"id": c["id"], "name": c.get("summary", "")} for c in items]}


@mcp.tool()
def list_events(start: str, end: str, calendar_ids: list[str] | None = None) -> dict:
    """List busy events between two RFC3339 datetimes (with timezone offset)."""
    events_api = _service().events()
    events = []
    for calendar_id in calendar_ids or ["primary"]:
        page_token = None
        while True:
            page = events_api.list(
                calendarId=calendar_id, timeMin=start, timeMax=end,
                singleEvents=True, orderBy="startTime", pageToken=page_token,
            ).execute()
            events += [e for e in (to_busy_event(calendar_id, ev) for ev in page.get("items", [])) if e]
            page_token = page.get("nextPageToken")
            if not page_token:
                break
    return {"events": events}


if __name__ == "__main__":
    mcp.run()  # stdio: never print() in this file
