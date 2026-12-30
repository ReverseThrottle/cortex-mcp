"""Opt-in read-only end-to-end tests against a real or sandbox Cortex tenant.

Enable explicitly with::

    CORTEX_MCP_E2E=1 \\
    CORTEX_MCP_PAPI_URL="https://api-your-tenant.xdr.us.paloaltonetworks.com" \\
    CORTEX_MCP_PAPI_AUTH_ID="12345" \\
    CORTEX_MCP_PAPI_AUTH_HEADER="your-api-key" \\
    poetry run pytest -m e2e

All tests in this module force write, secret, and endpoint-isolation flags off
so they never mutate tenant state.
"""

from __future__ import annotations

import json

import httpx2
import pytest
from fastmcp import Client

from config.config import DEFAULT_MCP_ALLOWED_HOSTS
from main import initialize_mcp_server, streamable_http_middleware

from .helpers import E2EConfig, parse_streamable_http_result, parse_tool_json

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


async def test_live_tools_list_exposes_read_only_surface(e2e_client: Client) -> None:
    tools = await e2e_client.list_tools()
    names = {tool.name for tool in tools}

    assert {"get_tenant_info", "get_cases", "get_issues", "get_filtered_endpoints"} <= names
    assert names.isdisjoint({"update_case", "run_xql_query", "isolate_endpoint", "unisolate_endpoint"})


async def test_live_get_tenant_info(e2e_client: Client) -> None:
    result = await e2e_client.call_tool_mcp("get_tenant_info", {})
    assert result.is_error is False
    payload = parse_tool_json(result)
    assert payload, "Expected non-empty tenant info payload"


async def test_live_get_cases(e2e_client: Client) -> None:
    result = await e2e_client.call_tool_mcp("get_cases", {"filters": [], "search_from": 0, "search_to": 1})
    assert result.is_error is False
    payload = parse_tool_json(result)
    assert payload.get("success") == "true"
    assert "reply" in payload


async def test_live_get_issues(e2e_client: Client) -> None:
    result = await e2e_client.call_tool_mcp("get_issues", {"filters": [], "search_from": 0, "search_to": 1})
    assert result.is_error is False
    payload = parse_tool_json(result)
    assert payload.get("success") == "true"
    assert "reply" in payload


async def test_live_get_filtered_endpoints(e2e_client: Client) -> None:
    result = await e2e_client.call_tool_mcp(
        "get_filtered_endpoints",
        {"request_data": {"search_from": 0, "search_to": 1}},
    )
    assert result.is_error is False
    payload = parse_tool_json(result)
    assert "reply" in payload


async def test_live_streamable_http_ping_and_tenant_info(e2e_read_only_env: E2EConfig) -> None:
    auth_token = "e2e-local-bearer-token"
    mcp_path = "/api/v1/stream/mcp"
    server = await initialize_mcp_server(
        e2e_read_only_env.api_key_secret,
        e2e_read_only_env.api_key_id,
        e2e_read_only_env.papi_url,
        auth_token=auth_token,
    )
    app = server.http_app(
        path=mcp_path,
        stateless_http=True,
        host_origin_protection=True,
        allowed_hosts=DEFAULT_MCP_ALLOWED_HOSTS.split(","),
        allowed_origins=[],
        middleware=streamable_http_middleware(mcp_path, server, auth_token),
    )

    base_headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    init_body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    call_body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "get_tenant_info",
            "arguments": {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "cortex-mcp-e2e", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }

    transport = httpx2.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            ping = await client.get("/ping/")
            assert ping.status_code == 200
            assert ping.json() == {"status": "ok"}

            unauthenticated = await client.post(mcp_path, headers=base_headers, json=init_body)
            assert unauthenticated.status_code == 401

            initialized = await client.post(
                mcp_path,
                headers={**base_headers, "authorization": f"Bearer {auth_token}"},
                json=init_body,
            )
            assert initialized.status_code == 200
            session_id = initialized.headers.get("mcp-session-id")
            assert session_id

            response = await client.post(
                mcp_path,
                headers={
                    **base_headers,
                    "authorization": f"Bearer {auth_token}",
                    "mcp-protocol-version": "2026-07-28",
                    "mcp-method": "tools/call",
                    "mcp-name": "get_tenant_info",
                    "mcp-session-id": session_id,
                },
                json=call_body,
            )
            assert response.status_code == 200
            rpc_result = parse_streamable_http_result(response)
            assert rpc_result.get("isError", False) is False
            content_text = rpc_result["content"][0]["text"]
            assert isinstance(json.loads(content_text), dict)
