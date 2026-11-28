"""The public HTTP endpoint refuses to serve Garmin writes on a guessable path."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def load(monkeypatch, tmp_path, env):
    for k in ("MCP_PATH", "GARMIN_WRITE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("run_mcp_http_t", ROOT / "run_mcp_http.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PROJECT_DIR", tmp_path)  # no real .env
    return mod


def test_default_path_without_writes_still_serves(monkeypatch, tmp_path):
    assert load(monkeypatch, tmp_path, {}).resolve_path() == "/mcp"


def test_writes_on_guessable_path_refuse_to_start(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"GARMIN_WRITE_ENABLED": "1"})
    with pytest.raises(SystemExit):
        mod.resolve_path()


def test_writes_on_secret_path_start(monkeypatch, tmp_path):
    secret = "/mcp-" + "k" * 40
    mod = load(monkeypatch, tmp_path, {"GARMIN_WRITE_ENABLED": "1", "MCP_PATH": secret})
    assert mod.resolve_path() == secret


def test_malformed_path_refused(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path, {"MCP_PATH": "mcp?x=1"})
    with pytest.raises(SystemExit):
        mod.resolve_path()
