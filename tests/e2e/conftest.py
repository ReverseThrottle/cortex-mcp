"""Fixtures for opt-in end-to-end tests against a real or sandbox Cortex tenant."""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastmcp import Client, FastMCP

from config.config import reload_config
from main import initialize_mcp_server

from .helpers import E2EConfig, load_e2e_config

_READ_ONLY_OVERRIDES = {
    "MCP_WRITE_TOOLS_ENABLED": "false",
    "MCP_SECRET_TOOLS_ENABLED": "false",
    "MCP_ISOLATE_ENDPOINT_TOOL_ENABLED": "false",
    "MCP_TOOLS_ALLOW": "",
    "MCP_TOOLS_DENY": "",
}


@pytest.fixture
def e2e_config() -> E2EConfig:
    config, skip_reason = load_e2e_config()
    if config is None:
        pytest.skip(skip_reason or "Live Cortex E2E tests are disabled.")
    return config


@pytest.fixture
def e2e_read_only_env(monkeypatch: pytest.MonkeyPatch, e2e_config: E2EConfig):
    """Apply live E2E credentials with all mutating/secret tool flags forced off."""
    monkeypatch.setenv("CORTEX_MCP_PAPI_URL", e2e_config.papi_url)
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_ID", e2e_config.api_key_id)
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_HEADER", e2e_config.api_key_secret)
    monkeypatch.setenv("CORTEX_MCP_PAPI_KEY_TYPE", e2e_config.key_type)
    for key, value in _READ_ONLY_OVERRIDES.items():
        monkeypatch.setenv(key, value)
    reload_config()
    yield e2e_config
    monkeypatch.undo()
    reload_config()


@pytest_asyncio.fixture
async def e2e_server(e2e_read_only_env: E2EConfig) -> FastMCP:
    return await initialize_mcp_server(
        e2e_read_only_env.api_key_secret,
        e2e_read_only_env.api_key_id,
        e2e_read_only_env.papi_url,
    )


@pytest_asyncio.fixture
async def e2e_client(e2e_server: FastMCP):
    async with Client(e2e_server, mode="2026-07-28") as client:
        yield client
