#!/usr/bin/env python3
"""Serve the Garmin MCP server over streamable HTTP for the claude.ai connector.

The endpoint is public (Caddy -> 127.0.0.1:8765) and the MCP protocol here has no
login of its own, so this file is the lock on the door. Two keys open it:

* ``MCP_API_KEY`` (preferred) — the client sends ``Authorization: Bearer <key>``
  (or ``X-API-Key: <key>``) to ``https://<host>/mcp``. The claude.ai custom
  connector takes this under "Request headers". A header never shows up in a URL,
  a screenshot of the connector list, or a log line.
* ``MCP_PATH`` — a secret URL path such as ``/mcp-<32+ random characters>``, for
  clients that cannot send headers (the FitBodAI dashboard). Requests on it are let
  in without a header.

Generate either with ``python3 -c "import secrets;print(secrets.token_urlsafe(32))"``.
With neither set, ``/mcp`` is served openly (read-only) and a warning is printed.

Writing to Garmin (``GARMIN_WRITE_ENABLED=1``) is refused at startup unless at least
one key is set: an endpoint anyone can find must never change the account.

``GET /healthz`` answers ``ok <commit>`` without touching the server; the auto-deploy
timer uses it to check that the new version (and not the old process) came up.
"""
import hmac
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
sys.path.insert(0, str(PROJECT_DIR))

DUCKDNS_HOST = "aroncsikos.duckdns.org"
HOST = "127.0.0.1"
PORT = 8765
ALLOWED_HOSTS = [DUCKDNS_HOST, f"{DUCKDNS_HOST}:443", "127.0.0.1", f"127.0.0.1:{PORT}", "localhost", f"localhost:{PORT}"]
ALLOWED_ORIGINS = [f"https://{DUCKDNS_HOST}"]
INNER_PATH = "/mcp"  # where the MCP app itself is mounted; the gate maps outside paths onto it
MIN_SECRET_LEN = 28  # "/mcp-" + at least 23 random characters
MIN_KEY_LEN = 32


@dataclass(frozen=True)
class GateConfig:
    api_key: str  # "" = no header key
    secret_path: str  # "" = no secret path
    writes: bool

    @property
    def open(self) -> bool:
        """No key at all: /mcp is served to anyone (read-only, refused for writes)."""
        return not self.api_key and not self.secret_path


def _load_env() -> None:
    env_file = PROJECT_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def resolve_config() -> GateConfig:
    """Read and check the keys; exits if the configuration would expose writes."""
    _load_env()
    key = os.environ.get("MCP_API_KEY", "").strip()
    if key and len(key) < MIN_KEY_LEN:
        sys.exit(f"MCP_API_KEY is too short ({len(key)} characters, needs {MIN_KEY_LEN}+).")
    if any(c.isspace() for c in key):
        sys.exit("MCP_API_KEY must not contain whitespace.")

    path = os.environ.get("MCP_PATH", "").strip()
    if path in ("", INNER_PATH):
        path = ""
    else:
        if not path.startswith("/") or any(c in path for c in " ?#"):
            sys.exit(f"MCP_PATH must be a plain path starting with '/', got {path[:12]!r}…")
        if len(path) < MIN_SECRET_LEN:
            sys.exit(
                f"MCP_PATH is set but too short to be a secret ({MIN_SECRET_LEN}+ characters needed); "
                "remove it to serve on /mcp."
            )

    writes = os.environ.get("GARMIN_WRITE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    cfg = GateConfig(api_key=key, secret_path=path, writes=writes)
    if writes and cfg.open:
        sys.exit(
            "GARMIN_WRITE_ENABLED is set but neither MCP_API_KEY nor a secret MCP_PATH is. "
            "Refusing to serve Garmin writes on an open URL."
        )
    if cfg.open:
        print("WARNING: /mcp is served without any key; set MCP_API_KEY.", file=sys.stderr)
    return cfg


def resolve_path() -> str:
    """Backward-compatible helper: the public path clients without a header should use."""
    cfg = resolve_config()
    return cfg.secret_path or INNER_PATH


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


def key_matches(scope, api_key: str) -> bool:
    if not api_key:
        return False
    supplied = ""
    auth = _header(scope, b"authorization")
    if auth[:7].lower() == "bearer ":
        supplied = auth[7:].strip()
    if not supplied:
        supplied = _header(scope, b"x-api-key").strip()
    return bool(supplied) and hmac.compare_digest(supplied.encode(), api_key.encode())


class AuthGate:
    """ASGI middleware in front of the MCP app.

    * ``GET /healthz`` -> 200 ``ok <commit>``
    * the secret path (if set) -> passed through, rewritten to the inner path
    * ``/mcp`` -> passed through only with the right header key (or when no key is set at all)
    * anything else -> 404, so the endpoint does not advertise itself
    """

    def __init__(self, app, cfg: GateConfig, commit: str = ""):
        self.app = app
        self.cfg = cfg
        self.health = ("ok " + commit).strip().encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)  # lifespan: the session manager needs it
        path = scope.get("path", "")
        if path == "/healthz" and scope["type"] == "http":
            return await _respond(send, 200, self.health, "text/plain")
        if self.cfg.secret_path and path == self.cfg.secret_path:
            inner = dict(scope)
            inner["path"] = INNER_PATH
            inner["raw_path"] = INNER_PATH.encode()
            return await self.app(inner, receive, send)
        if path == INNER_PATH:
            if self.cfg.open or key_matches(scope, self.cfg.api_key):
                return await self.app(scope, receive, send)
            if self.cfg.api_key:
                return await _respond(
                    send, 401, json.dumps({"error": "unauthorized"}).encode(), "application/json",
                    extra=[(b"www-authenticate", b'Bearer realm="garmin-mcp"')],
                )
        return await _respond(send, 404, b"not found", "text/plain")


async def _respond(send, status: int, body: bytes, ctype: str, extra=None):
    headers = [(b"content-type", ctype.encode()), (b"content-length", str(len(body)).encode())]
    headers += extra or []
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def build_app(mcp, cfg: GateConfig):
    """The MCP Starlette app (SDK v2 or v1) wrapped in the gate."""
    from mcp.server.transport_security import TransportSecuritySettings

    security = TransportSecuritySettings(allowed_hosts=ALLOWED_HOSTS, allowed_origins=ALLOWED_ORIGINS)
    try:  # SDK v2 (MCPServer): everything is a keyword argument
        inner = mcp.streamable_http_app(streamable_http_path=INNER_PATH, transport_security=security, host=HOST)
    except TypeError:  # SDK v1 (FastMCP): configured through .settings
        mcp.settings.streamable_http_path = INNER_PATH
        mcp.settings.host = HOST
        mcp.settings.port = PORT
        try:
            mcp.settings.transport_security = security
        except Exception:
            pass
        inner = mcp.streamable_http_app()
    return AuthGate(inner, cfg, running_commit(PROJECT_DIR))


def running_commit(root: Path) -> str:
    """The checked-out commit (12 characters) read from .git, or "" outside a checkout."""
    try:
        from garmin_mcp.server import _deploy_status

        return _deploy_status(root).get("running_commit") or ""
    except Exception:
        return ""


def describe(cfg: GateConfig) -> str:
    parts = []
    if cfg.api_key:
        parts.append(f"https://{DUCKDNS_HOST}{INNER_PATH} with a Bearer key")
    if cfg.secret_path:
        parts.append(f"https://{DUCKDNS_HOST}{cfg.secret_path[:8]}… (secret path)")
    if cfg.open:
        parts.append(f"https://{DUCKDNS_HOST}{INNER_PATH} OPEN")
    return "; ".join(parts) + ("; Garmin writes ON" if cfg.writes else "")


if __name__ == "__main__":
    cfg = resolve_config()
    import uvicorn

    from garmin_mcp.server import mcp

    print(f"Starting Garmin MCP HTTP server on {HOST}:{PORT}: {describe(cfg)}")
    uvicorn.run(build_app(mcp, cfg), host=HOST, port=PORT, log_level="info", access_log=False)  # access lines would log the secret path
