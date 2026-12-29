"""
One-time Google login for the read-only MCP servers.

Usage (from the project root, in your own terminal, because it opens a browser):
    python scripts/auth_google.py

Needs secrets/credentials.json (a "Desktop app" OAuth client from Google Cloud).
Writes one token file per server into secrets/, each with only its own scope.
Re-run it if a server reports an invalid token (Testing-mode tokens expire after 7 days).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow "mcp_servers" import

from google_auth_oauthlib.flow import InstalledAppFlow

from mcp_servers.google_auth import CLIENT_SECRETS, SCOPES, token_path


def main():
    if not CLIENT_SECRETS.exists():
        sys.exit(f"Missing {CLIENT_SECRETS}. Download your Desktop OAuth client JSON there first.")
    for server, scopes in SCOPES.items():
        print(f"Signing in for {server} ({', '.join(scopes)}) ...")
        creds = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS), scopes).run_local_server(port=0)
        token_path(server).write_text(creds.to_json())
        print(f"  saved {token_path(server)}")


if __name__ == "__main__":
    main()
