"""The public HTTP endpoint: who gets in, and when Garmin writes are allowed to start."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
KEY = "k" * 43
SECRET = "/mcp-" + "s" * 40


def load(monkeypatch, tmp_path, env):
    for k in ("MCP_PATH", "MCP_API_KEY", "GARMIN_WRITE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("run_mcp_http_t", ROOT / "run_mcp_http.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PROJECT_DIR", tmp_path)  # no real .env
    return mod


# --- configuration ----------------------------------------------------------


def test_no_keys_serves_open_read_only(monkeypatch, tmp_path):
    cfg = load(monkeypatch, tmp_path, {}).resolve_config()
    assert cfg.open and not cfg.writes


def test_writes_without_any_key_refuse_to_start(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"GARMIN_WRITE_ENABLED": "1"})
    with pytest.raises(SystemExit):
        mod.resolve_config()


def test_writes_with_header_key_start(monkeypatch, tmp_path):
    cfg = load(monkeypatch, tmp_path, {"GARMIN_WRITE_ENABLED": "1", "MCP_API_KEY": KEY}).resolve_config()
    assert cfg.writes and cfg.api_key == KEY and not cfg.secret_path


def test_writes_with_secret_path_start(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"GARMIN_WRITE_ENABLED": "1", "MCP_PATH": SECRET})
    assert mod.resolve_config().secret_path == SECRET
    assert mod.resolve_path() == SECRET


def test_short_key_refused(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"MCP_API_KEY": "short"})
    with pytest.raises(SystemExit):
        mod.resolve_config()


def test_short_secret_path_refused(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"MCP_PATH": "/mcp-abc"})
    with pytest.raises(SystemExit):
        mod.resolve_config()


def test_plain_mcp_path_means_no_secret_path(monkeypatch, tmp_path):
    cfg = load(monkeypatch, tmp_path, {"MCP_PATH": "/mcp", "MCP_API_KEY": KEY}).resolve_config()
    assert cfg.secret_path == "" and cfg.api_key == KEY


def test_malformed_path_refused(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"MCP_PATH": "mcp?x=1" + "x" * 30})
    with pytest.raises(SystemExit):
        mod.resolve_config()


def test_env_file_is_read(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {})
    (tmp_path / ".env").write_text(f"MCP_API_KEY={KEY}\nGARMIN_WRITE_ENABLED=1\n")
    cfg = mod.resolve_config()
    assert cfg.api_key == KEY and cfg.writes


# --- the gate ---------------------------------------------------------------


def run_gate(mod, cfg, path, headers=(), scope_type="http"):
    seen = {}

    async def inner(scope, receive, send):
        seen["path"] = scope.get("path")
        seen["type"] = scope["type"]
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"inner"})

    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {"type": scope_type, "path": path, "raw_path": path.encode(), "headers": list(headers)}
    asyncio.run(mod.AuthGate(inner, cfg)(scope, receive, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, seen


@pytest.fixture
def mod(monkeypatch, tmp_path):
    return load(monkeypatch, tmp_path, {})


def cfg(mod, key="", secret="", writes=False):
    return mod.GateConfig(api_key=key, secret_path=secret, writes=writes)


def test_healthz_is_ok_without_key(mod):
    assert run_gate(mod, cfg(mod, KEY), "/healthz")[0] == 200


def test_healthz_names_the_commit(mod):
    sent = []

    async def send(m):
        sent.append(m)

    async def inner(*a):
        raise AssertionError("health must not reach the app")

    scope = {"type": "http", "path": "/healthz", "headers": []}
    asyncio.run(mod.AuthGate(inner, cfg(mod, KEY), "abc123def456")(scope, None, send))
    assert sent[1]["body"] == b"ok abc123def456"


def test_running_commit_reads_the_checkout(mod):
    assert len(mod.running_commit(ROOT)) == 12  # the repo the tests run from
    assert mod.running_commit(Path("/nonexistent")) == ""


def test_mcp_without_header_is_401(mod):
    status, seen = run_gate(mod, cfg(mod, KEY), "/mcp")
    assert status == 401 and not seen


def test_mcp_with_wrong_key_is_401(mod):
    status, seen = run_gate(mod, cfg(mod, KEY), "/mcp", [(b"authorization", b"Bearer " + b"x" * 43)])
    assert status == 401 and not seen


def test_mcp_with_bearer_passes(mod):
    status, seen = run_gate(mod, cfg(mod, KEY), "/mcp", [(b"authorization", f"Bearer {KEY}".encode())])
    assert status == 200 and seen["path"] == "/mcp"


def test_bearer_scheme_is_case_insensitive(mod):
    status, _ = run_gate(mod, cfg(mod, KEY), "/mcp", [(b"Authorization", f"bearer {KEY}".encode())])
    assert status == 200


def test_mcp_with_x_api_key_passes(mod):
    status, _ = run_gate(mod, cfg(mod, KEY), "/mcp", [(b"x-api-key", KEY.encode())])
    assert status == 200


def test_secret_path_passes_and_is_rewritten(mod):
    status, seen = run_gate(mod, cfg(mod, KEY, SECRET), SECRET)
    assert status == 200 and seen["path"] == "/mcp"


def test_secret_path_prefix_or_suffix_does_not_pass(mod):
    assert run_gate(mod, cfg(mod, KEY, SECRET), SECRET[:-1])[0] == 404
    assert run_gate(mod, cfg(mod, KEY, SECRET), SECRET + "x")[0] == 404


def test_secret_path_only_hides_plain_mcp(mod):
    status, seen = run_gate(mod, cfg(mod, secret=SECRET), "/mcp", [(b"authorization", f"Bearer {KEY}".encode())])
    assert status == 404 and not seen


def test_unknown_path_is_404(mod):
    assert run_gate(mod, cfg(mod, KEY), "/admin")[0] == 404


def test_open_mode_passes_mcp(mod):
    assert run_gate(mod, cfg(mod), "/mcp")[0] == 200


def test_lifespan_reaches_the_app(mod):
    _, seen = run_gate(mod, cfg(mod, KEY), "", scope_type="lifespan")
    assert seen["type"] == "lifespan"


# --- end to end with the real MCP app ---------------------------------------

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
HDRS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def test_real_server_behind_the_gate(monkeypatch, tmp_path):
    from starlette.testclient import TestClient

    mod = load(monkeypatch, tmp_path, {})
    from garmin_mcp.server import mcp

    app = mod.build_app(mcp, cfg(mod, KEY, SECRET, writes=True))
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.post("/mcp", json=INIT, headers=HDRS).status_code == 401
        ok = c.post("/mcp", json=INIT, headers={**HDRS, "authorization": f"Bearer {KEY}"})
        assert ok.status_code == 200, ok.text
        assert "serverInfo" in ok.text
        assert c.post(SECRET, json=INIT, headers=HDRS).status_code == 200
        assert c.get("/healthz").text.startswith("ok")
        assert c.post("/mcp-guess", json=INIT, headers=HDRS).status_code == 404
