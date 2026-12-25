import json
from pathlib import Path

from tomato.allinone import app
from tomato.common import asyncpg_dsn


def test_allinone_routes_are_mounted():
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/v1/chat/completions" in paths
    assert "/healthz" in paths
    assert "/livez" in paths
    assert "/api/dashboard" in paths
    assert "/agent/refund" in paths


def test_openrouter_free_provider_is_configured():
    cfg = json.loads((Path(__file__).resolve().parents[1] / "config" / "providers.json").read_text())
    assert cfg["providers"]["openrouter"]["key_env"] == "OPENROUTER_API_KEY"
    assert cfg["providers"]["openrouter"]["models"][0]["id"] == "openrouter/free"
    assert cfg["providers"]["openrouter"]["models"][0]["usd_in"] == 0
    assert cfg["providers"]["openrouter"]["models"][0]["usd_out"] == 0


def test_neon_dsn_drops_libpq_channel_binding_parameter():
    dsn = asyncpg_dsn("postgresql://user:pass@host/db?sslmode=require&channel_binding=require")
    assert "sslmode=require" in dsn
    assert "channel_binding" not in dsn
