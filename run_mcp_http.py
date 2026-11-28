#!/usr/bin/env python3
"""Serve the Garmin MCP server over streamable HTTP for the claude.ai connector.

The endpoint is public (Caddy -> 127.0.0.1:8765) and the MCP protocol here has no
login of its own, so the URL path is the secret: set ``MCP_PATH`` in ``.env`` to
something unguessable, e.g. ``/mcp-<32+ random characters>``
(``python3 -c "import secrets;print('/mcp-'+secrets.token_urlsafe(32))"``)
and put the full URL into the claude.ai connector and the FitBodAI dashboard.

Writing to Garmin (``GARMIN_WRITE_ENABLED=1``) is refused at startup unless such a
secret path is set: an endpoint anyone can find must never change the account.
"""
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
sys.path.insert(0, str(PROJECT_DIR))

DUCKDNS_HOST = "aroncsikos.duckdns.org"
HOST = "127.0.0.1"
PORT = 8765
ALLOWED_HOSTS = [DUCKDNS_HOST, f"{DUCKDNS_HOST}:443", "127.0.0.1", f"127.0.0.1:{PORT}", "localhost", f"localhost:{PORT}"]
ALLOWED_ORIGINS = [f"https://{DUCKDNS_HOST}"]
MIN_SECRET_LEN = 28  # "/mcp-" + at least 23 random characters


def _load_env() -> None:
    env_file = PROJECT_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def resolve_path() -> str:
    """The URL path to serve on; exits if the configuration would expose writes."""
    _load_env()
    path = os.environ.get("MCP_PATH", "/mcp").strip() or "/mcp"
    if not path.startswith("/") or any(c in path for c in " ?#"):
        sys.exit(f"MCP_PATH must be a plain path starting with '/', got {path!r}")
    secret = len(path) >= MIN_SECRET_LEN
    writes = os.environ.get("GARMIN_WRITE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    if writes and not secret:
        sys.exit(
            "GARMIN_WRITE_ENABLED is set but MCP_PATH is not a secret path "
            f"(needs {MIN_SECRET_LEN}+ characters). Refusing to serve Garmin writes on a guessable URL."
        )
    if not secret:
        print("WARNING: serving on a guessable path; set MCP_PATH to a secret path.", file=sys.stderr)
    return path


if __name__ == "__main__":
    path = resolve_path()
    from garmin_mcp.server import mcp

    shown = path if len(path) < MIN_SECRET_LEN else path[:8] + "…"
    print(f"Starting Garmin MCP HTTP server on {HOST}:{PORT}, public via https://{DUCKDNS_HOST}{shown}")
    try:  # v1 reads the path from settings; v2 takes it as a run() argument below
        mcp.settings.streamable_http_path = path
    except Exception:
        pass
    try:
        from mcp.server.transport_security import TransportSecuritySettings
        mcp.run(
            transport="streamable-http",
            host=HOST,
            port=PORT,
            streamable_http_path=path,
            transport_security=TransportSecuritySettings(
                allowed_hosts=ALLOWED_HOSTS,
                allowed_origins=ALLOWED_ORIGINS,
            ),
        )
    except TypeError as e:
        print(f"v2-style run() failed ({e}), falling back to v1 .settings API")
        mcp.settings.host = HOST
        mcp.settings.port = PORT
        try:
            mcp.settings.transport_security.allowed_hosts = ALLOWED_HOSTS
            mcp.settings.transport_security.allowed_origins = ALLOWED_ORIGINS
        except AttributeError:
            pass
        mcp.run(transport="streamable-http")
