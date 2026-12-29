"""
Shared Google OAuth helper for the MCP servers and scripts/auth_google.py.

The servers only LOAD and REFRESH tokens. The browser login happens once in
scripts/auth_google.py, because a stdio server cannot open an interactive login.
Each server has its own token file and its own narrow read-only scope.
"""

from pathlib import Path

SECRETS = Path(__file__).resolve().parent.parent / "secrets"
CLIENT_SECRETS = SECRETS / "credentials.json"

SCOPES = {
    "gmail_read": ["https://www.googleapis.com/auth/gmail.readonly"],
    "calendar_read": ["https://www.googleapis.com/auth/calendar.readonly"],
}


def token_path(server: str) -> Path:
    return SECRETS / f"{server}.token.json"


def load_credentials(server: str):
    """Return valid credentials for one server, refreshing them if they expired."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = token_path(server)
    if not path.exists():
        raise RuntimeError(f"No token for {server}. Run: python scripts/auth_google.py")

    creds = Credentials.from_authorized_user_file(str(path), SCOPES[server])
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        path.write_text(creds.to_json())  # keep the refreshed access token for next time
        return creds
    raise RuntimeError(f"Token for {server} is invalid. Run: python scripts/auth_google.py")
