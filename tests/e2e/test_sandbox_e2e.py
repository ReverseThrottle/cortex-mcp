"""Full-stack end-to-end tests against an in-process sandbox Cortex tenant.

Unlike unit tests that stub ``get_fetcher``, these tests boot the complete
server via ``initialize_mcp_server`` (builtin modules, bundled OpenAPI specs,
and the full middleware pipeline) and exercise both ``fastmcp.Client`` and the
Streamable HTTP ASGI app against a realistic sandbox Cortex PAPI transport.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx2 as httpx
import pytest
from fastmcp import Client

from config.config import DEFAULT_MCP_ALLOWED_HOSTS, reload_config
from main import initialize_mcp_server, streamable_http_middleware
from pkg.client import PAPIClient

from .helpers import (
    E2EConfig,
    load_e2e_config,
    parse_streamable_http_result,
    parse_tool_json,
)


def _install_sandbox_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    original_init = PAPIClient.__init__

    def init_with_sandbox(self, *args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        original_init(self, *args, **kwargs)

    async def no_retry_wait(self, attempt: int) -> None:
        return None

    monkeypatch.setattr(PAPIClient, "__init__", init_with_sandbox)
    monkeypatch.setattr(PAPIClient, "_pause_before_retry", no_retry_wait)


@pytest.fixture
def sandbox_env(monkeypatch: pytest.MonkeyPatch):
    def configure(
        *,
        papi_url: str = "https://sandbox.xdr.example.invalid",
        api_key_id: str = "77",
        api_key_secret: str = "sandbox-secret-key",
        key_type: str = "standard",
    ) -> dict[str, str]:
        monkeypatch.setenv("CORTEX_MCP_PAPI_URL", papi_url)
        monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_ID", api_key_id)
        monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_HEADER", api_key_secret)
        monkeypatch.setenv("CORTEX_MCP_PAPI_KEY_TYPE", key_type)
        monkeypatch.setenv("MCP_WRITE_TOOLS_ENABLED", "false")
        monkeypatch.setenv("MCP_SECRET_TOOLS_ENABLED", "false")
        monkeypatch.setenv("MCP_ISOLATE_ENDPOINT_TOOL_ENABLED", "false")
        monkeypatch.setenv("MCP_TOOLS_ALLOW", "")
        monkeypatch.setenv("MCP_TOOLS_DENY", "")
        reload_config()
        return {
            "papi_url": papi_url,
            "api_key_id": api_key_id,
            "api_key_secret": api_key_secret,
            "key_type": key_type,
        }

    yield configure
    monkeypatch.undo()
    reload_config()


def test_e2e_gating_requires_explicit_opt_in_and_credentials() -> None:
    full_creds = {
        "CORTEX_MCP_PAPI_URL": "https://tenant.example",
        "CORTEX_MCP_PAPI_AUTH_ID": "42",
        "CORTEX_MCP_PAPI_AUTH_HEADER": "super-secret-token",
    }

    # Credentials alone must never trigger live tenant calls without CORTEX_MCP_E2E=1.
    cfg, reason = load_e2e_config(full_creds)
    assert cfg is None
    assert reason is not None
    assert "CORTEX_MCP_E2E=1" in reason
    assert "super-secret-token" not in reason

    # Opt-in with partial credentials names missing vars and never leaks secrets.
    cfg, reason = load_e2e_config(
        {
            "CORTEX_MCP_E2E": "true",
            "CORTEX_MCP_PAPI_AUTH_HEADER": "super-secret-token",
        }
    )
    assert cfg is None
    assert reason is not None
    assert "CORTEX_MCP_PAPI_URL" in reason
    assert "CORTEX_MCP_PAPI_AUTH_ID" in reason
    assert "super-secret-token" not in reason

    # Valid opt-in + credentials returns a populated E2EConfig.
    cfg, reason = load_e2e_config({**full_creds, "CORTEX_MCP_E2E": "1"})
    assert reason is None
    assert cfg == E2EConfig(
        papi_url="https://tenant.example",
        api_key_id="42",
        api_key_secret="super-secret-token",
        key_type="standard",
    )

    cfg_adv, reason_adv = load_e2e_config(
        {**full_creds, "CORTEX_MCP_E2E": "yes", "CORTEX_MCP_PAPI_KEY_TYPE": "advanced"}
    )
    assert reason_adv is None
    assert cfg_adv is not None and cfg_adv.key_type == "advanced"

    with pytest.raises(ValueError, match="CORTEX_MCP_PAPI_KEY_TYPE"):
        load_e2e_config({**full_creds, "CORTEX_MCP_E2E": "1", "CORTEX_MCP_PAPI_KEY_TYPE": "legacy"})


@pytest.mark.asyncio
async def test_sandbox_full_server_handwritten_and_openapi_tools(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_env,
) -> None:
    creds = sandbox_env()
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    def sandbox_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        recorded.append((request.method, str(request.url), dict(request.headers), body))

        assert request.url.host == "api-sandbox.xdr.example.invalid"
        assert request.headers["authorization"] == creds["api_key_secret"]
        assert request.headers["x-xdr-auth-id"] == creds["api_key_id"]

        path = request.url.path
        if path == "/public_api/v1/system/get_tenant_info":
            return httpx.Response(200, json={"reply": {"tenant_name": "sandbox-xsiam", "license": "PRO"}})
        if path == "/public_api/v1/case/search/":
            return httpx.Response(200, json={"reply": {"total_count": 1, "cases": [{"case_id": 42}]}})
        if path == "/public_api/v1/issue/search/":
            return httpx.Response(200, json={"reply": {"total_count": 1, "issues": [{"id": 99}]}})
        if path == "/public_api/v1/endpoints/get_endpoint/":
            return httpx.Response(
                200,
                json={"reply": {"total_count": 1, "result_count": 1, "endpoints": [{"endpoint_id": "ep-1"}]}},
            )
        return httpx.Response(404, json={"reply": {"err_msg": f"unhandled sandbox route: {path}"}})

    _install_sandbox_transport(monkeypatch, sandbox_handler)

    server = await initialize_mcp_server(creds["api_key_secret"], creds["api_key_id"], creds["papi_url"])
    async with Client(server, mode="2026-07-28") as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {"get_tenant_info", "get_cases", "get_issues", "get_filtered_endpoints"} <= names
        assert names.isdisjoint({"update_case", "run_xql_query", "isolate_endpoint", "unisolate_endpoint"})

        tenant = await client.call_tool_mcp("get_tenant_info", {})
        assert tenant.is_error is False
        assert parse_tool_json(tenant)["reply"]["tenant_name"] == "sandbox-xsiam"

        cases = await client.call_tool_mcp(
            "get_cases",
            {"filters": [{"field": "id", "operator": "in", "value": ["42"]}], "search_from": 0, "search_to": 5},
        )
        assert cases.is_error is False
        cases_body = parse_tool_json(cases)
        assert cases_body["success"] == "true"
        assert cases_body["reply"]["cases"] == [{"case_id": 42}]

        issues = await client.call_tool_mcp("get_issues", {"filters": [], "search_from": 0, "search_to": 5})
        assert issues.is_error is False
        issues_body = parse_tool_json(issues)
        assert issues_body["success"] == "true"
        assert issues_body["reply"]["issues"] == [{"id": 99}]

        endpoints = await client.call_tool_mcp(
            "get_filtered_endpoints",
            {"request_data": {"search_from": 0, "search_to": 1}},
        )
        assert endpoints.is_error is False
        assert parse_tool_json(endpoints)["reply"]["endpoints"] == [{"endpoint_id": "ep-1"}]

    assert len(recorded) == 4
    case_body = recorded[1][3]
    assert case_body["request_data"]["filters"] == [{"field": "id", "operator": "in", "value": [42]}]


@pytest.mark.asyncio
async def test_sandbox_streamable_http_auth_and_tool_call(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_env,
) -> None:
    creds = sandbox_env()

    def sandbox_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/public_api/v1/case/search/":
            return httpx.Response(200, json={"reply": {"total_count": 1, "cases": [{"case_id": 7}]}})
        return httpx.Response(404, json={"reply": {"err_msg": "not found"}})

    _install_sandbox_transport(monkeypatch, sandbox_handler)

    auth_token = "sandbox-bearer-token"
    mcp_path = "/api/v1/stream/mcp"
    server = await initialize_mcp_server(
        creds["api_key_secret"],
        creds["api_key_id"],
        creds["papi_url"],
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
            "name": "get_cases",
            "arguments": {"filters": [], "search_from": 0, "search_to": 1},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "sandbox-e2e", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            ping = await client.get("/ping/")
            assert ping.status_code == 200
            assert ping.json() == {"status": "ok"}

            denied = await client.post(mcp_path, headers=base_headers, json=init_body)
            assert denied.status_code == 401

            initialized = await client.post(
                mcp_path,
                headers={**base_headers, "authorization": f"Bearer {auth_token}"},
                json=init_body,
            )
            assert initialized.status_code == 200
            session_id = initialized.headers.get("mcp-session-id")
            assert session_id

            ok = await client.post(
                mcp_path,
                headers={
                    **base_headers,
                    "authorization": f"Bearer {auth_token}",
                    "mcp-protocol-version": "2026-07-28",
                    "mcp-method": "tools/call",
                    "mcp-name": "get_cases",
                    "mcp-session-id": session_id,
                },
                json=call_body,
            )
            assert ok.status_code == 200
            rpc_result = parse_streamable_http_result(ok)
            assert rpc_result.get("isError", False) is False
            payload = json.loads(rpc_result["content"][0]["text"])
            assert payload["success"] == "true"
            assert payload["reply"]["cases"] == [{"case_id": 7}]


@pytest.mark.asyncio
async def test_sandbox_retries_transient_429_and_surfaces_401_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_env,
) -> None:
    creds = sandbox_env()
    counts = {"cases": 0, "issues": 0}

    def sandbox_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/public_api/v1/case/search/":
            counts["cases"] += 1
            if counts["cases"] == 1:
                return httpx.Response(429, json={"reply": {"err_code": 429, "err_msg": "rate limited"}})
            return httpx.Response(200, json={"reply": {"cases": [{"case_id": 11}]}})
        if request.url.path == "/public_api/v1/issue/search/":
            counts["issues"] += 1
            return httpx.Response(401, json={"reply": {"err_code": 401, "err_msg": "invalid api key"}})
        return httpx.Response(404, json={"reply": {"err_msg": "not found"}})

    _install_sandbox_transport(monkeypatch, sandbox_handler)

    server = await initialize_mcp_server(creds["api_key_secret"], creds["api_key_id"], creds["papi_url"])
    async with Client(server, mode="2026-07-28") as client:
        recovered = await client.call_tool_mcp("get_cases", {"filters": []})
        assert recovered.is_error is False
        assert parse_tool_json(recovered)["reply"]["cases"] == [{"case_id": 11}]
        assert counts["cases"] == 2

        unauthorized = await client.call_tool_mcp("get_issues", {"filters": []})
        unauthorized_body = parse_tool_json(unauthorized)
        assert unauthorized_body["success"] == "false"
        assert "401" in unauthorized_body["error"]
        assert counts["issues"] == 1


@pytest.mark.asyncio
async def test_sandbox_advanced_key_auth_headers_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_env,
) -> None:
    creds = sandbox_env(key_type="advanced")
    seen_headers: list[dict[str, str]] = []

    def sandbox_handler(request: httpx.Request) -> httpx.Response:
        headers = dict(request.headers)
        seen_headers.append(headers)

        nonce = headers["x-xdr-nonce"]
        timestamp = headers["x-xdr-timestamp"]
        expected = hashlib.sha256(f"{creds['api_key_secret']}{nonce}{timestamp}".encode()).hexdigest()
        assert headers["authorization"] == expected
        assert headers["x-xdr-auth-id"] == creds["api_key_id"]
        assert len(nonce) == 64

        if request.url.path == "/public_api/v1/system/get_tenant_info":
            return httpx.Response(200, json={"reply": {"tenant_name": "advanced-sandbox"}})
        if request.url.path == "/public_api/v1/case/search/":
            return httpx.Response(200, json={"reply": {"cases": []}})
        return httpx.Response(404, json={"reply": {"err_msg": "not found"}})

    _install_sandbox_transport(monkeypatch, sandbox_handler)

    server = await initialize_mcp_server(creds["api_key_secret"], creds["api_key_id"], creds["papi_url"])
    async with Client(server, mode="2026-07-28") as client:
        tenant = await client.call_tool_mcp("get_tenant_info", {})
        assert tenant.is_error is False
        assert parse_tool_json(tenant)["reply"]["tenant_name"] == "advanced-sandbox"

        cases = await client.call_tool_mcp("get_cases", {"filters": []})
        assert cases.is_error is False
        assert parse_tool_json(cases)["success"] == "true"

    assert len(seen_headers) == 2
    assert seen_headers[0]["x-xdr-nonce"] != seen_headers[1]["x-xdr-nonce"]
