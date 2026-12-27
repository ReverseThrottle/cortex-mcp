"""Guards for the dynamic-tool-registration leftovers removed in issue #169."""

import logging

import pytest
from fastmcp import FastMCP

import main
from service.cortex_mcp.server import create_mcp_lifespan


def test_main_has_no_module_level_server():
    # async_main and initialize_mcp_server build their own servers; a
    # module-level FastMCP instance is dead weight that can drift silently.
    assert not hasattr(main, "mcp")


@pytest.mark.asyncio
async def test_lifespan_startup_does_not_log_obsolete_registration(caplog):
    lifespan = create_mcp_lifespan("key", "id")
    with caplog.at_level(logging.INFO, logger="Cortex MCP"):
        async with lifespan(FastMCP("lifespan-test")) as context:
            assert context.auth_headers == {"Authorization": "key", "X-XDR-AUTH-ID": "id"}
    assert caplog.text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key,api_key_id", [(None, None), ("key", None), (None, "id"), ("", "id")])
async def test_lifespan_requires_both_credentials(api_key, api_key_id):
    lifespan = create_mcp_lifespan(api_key, api_key_id)
    with pytest.raises(ValueError, match="Missing authentication headers"):
        async with lifespan(FastMCP("lifespan-test")):
            pass
