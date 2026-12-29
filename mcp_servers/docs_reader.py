"""
Document Reader MCP Server: read-only access to the inbox/ drop folder.

Run by McpProvider as:  python -m mcp_servers.docs_reader   (stdio transport)

Tools:
    list_documents()     -> {"documents": [file names]}
    read_document(name)  -> {"name": ..., "text": ...}

Hard limits: reads only inside inbox/ (path traversal blocked), no write/delete,
PDFs capped at MAX_PDF_PAGES pages.
"""

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

INBOX = (Path(__file__).resolve().parent.parent / "inbox").resolve()
ALLOWED_SUFFIXES = {".txt", ".md", ".pdf"}
MAX_PDF_PAGES = 20

mcp = MCPServer("docs-reader")


@mcp.tool()
def list_documents() -> dict:
    """List the readable documents in the inbox drop folder."""
    if not INBOX.exists():
        return {"documents": []}
    names = sorted(p.name for p in INBOX.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES)
    return {"documents": names}


@mcp.tool()
def read_document(name: str) -> dict:
    """Return the text of one document from the inbox drop folder."""
    path = (INBOX / name).resolve()
    if not path.is_relative_to(INBOX):  # e.g. "../.env" resolves outside inbox/
        raise ToolError(f"'{name}' is outside the inbox folder")
    if not path.is_file() or path.suffix.lower() not in ALLOWED_SUFFIXES:
        raise ToolError(f"'{name}' is not a readable inbox document")

    if path.suffix.lower() == ".pdf":
        import pdfplumber  # imported lazily: only needed for PDFs
        with pdfplumber.open(path) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages[:MAX_PDF_PAGES])
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    return {"name": path.name, "text": text}


if __name__ == "__main__":
    mcp.run()  # stdio: stdout is the protocol channel, so never print() in this file
