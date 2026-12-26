"""
Cortex MCP Server Main Module

This module serves as the entry point for the Cortex MCP (Model Context Protocol) Server.
It handles server initialization, signal handling for graceful shutdown, and manages
the async event loop for the MCP server operations.

The server can operate in different transport modes (stdio, streamable-http) and integrates
with XSIAM (Extended Security Intelligence and Automation Management) services.
"""

import asyncio
import logging
import signal
import sys
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.providers.openapi.routing import MCPType
from starlette.middleware import Middleware

from config.config import get_config
from pkg.call_deadline import ToolCallDeadlineMiddleware
from pkg.client import PAPIClient
from pkg.input_validation import JsonSchemaInputMiddleware
from pkg.portkey_session import PortkeySessionAdapter
from pkg.protocol_header import ModernProtocolHeaderMiddleware
from pkg.response_envelope import ResponseEnvelopeMiddleware
from pkg.setup_logging import setup_logging
from pkg.startup_checks import (
    check_http_transport_security,
    check_tool_controls,
    check_write_confirmation,
)
from pkg.tool_classification import catalog_tool_enabled, side_effect_from_route
from pkg.tool_presentation import annotate_openapi_component
from pkg.tool_rate_limit import ToolCallRateLimitMiddleware
from pkg.util import bundle_openapi_from_folders, csv_list, get_papi_url
from pkg.write_confirmation import WriteConfirmationMiddleware
from service.cortex_mcp.server import create_mcp_server
from usecase.builtin_components.content_exports import BINARY_EXPORT_OPERATION_IDS
from usecase.module_util import discover_and_register_modules
from version import __version__

logger = logging.getLogger("Cortex MCP")

mcp = FastMCP()


async def shutdown(sig: signal.Signals, loop: asyncio.AbstractEventLoop):
    """
    Handle graceful shutdown of the Cortex MCP Server.

    This function is called when the server receives termination signals (SIGINT/SIGTERM).
    It cancels all running tasks and stops the event loop cleanly.

    Args:
        sig (signal.Signals): The signal that triggered the shutdown (SIGINT or SIGTERM)
        loop (asyncio.AbstractEventLoop): The current asyncio event loop to be stopped

    Returns:
        None
    """
    logger.info(f"Received exit signal {sig.name}...")

    # Get all running tasks except the current shutdown task
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    [task.cancel() for task in tasks]

    logger.info("Cancelling outstanding tasks")
    # Wait for all tasks to complete or be canceled
    await asyncio.gather(*tasks, return_exceptions=True)

    logger.info("Stopping the event loop")
    loop.stop()


def _handshake_capabilities_for(mcp: FastMCP) -> Callable[[str], Mapping[str, Any]]:
    """Return the capabilities the app advertises for a negotiated protocol era.

    Derived from the low-level server's handler set and notification options,
    so the adapter tracks FastMCP capability changes instead of duplicating
    them. The legacy initialize path negotiates only handshake versions; the
    protocol version is passed through so a modern era would derive its own
    listChanged/subscribe flags too.
    """
    low_level = mcp._mcp_server

    def capabilities(protocol_version: str) -> Mapping[str, Any]:
        advertised = low_level.get_capabilities(
            notification_options=low_level.notification_options,
            protocol_version=protocol_version,
        )
        return advertised.model_dump(by_alias=True, mode="json", exclude_none=True)

    return capabilities


def streamable_http_middleware(path: str, mcp: FastMCP, auth_token: str = "") -> list[Middleware]:
    """Middleware in front of the stateless Streamable HTTP handler.

    The adapter is outside the protocol-header check. Host and origin
    protection is installed by FastMCP further out, so a rejected host does
    not reach the adapter. The handler itself stays ``stateless_http``.
    """
    return [
        Middleware(
            PortkeySessionAdapter,
            path=path,
            auth_token=auth_token,
            handshake_capabilities=_handshake_capabilities_for(mcp),
        ),
        Middleware(ModernProtocolHeaderMiddleware),
    ]


def resolve_transport(transport: str) -> str:
    """Return the FastMCP transport name.

    ``http`` is the Streamable HTTP alias. ``sse`` is the retired HTTP+SSE
    transport and is rejected before the server starts.
    """
    if transport == "stdio":
        return "stdio"
    if transport in {"streamable-http", "http"}:
        return "streamable-http"
    if transport == "sse":
        raise ValueError(
            "MCP_TRANSPORT=sse is not supported. The deprecated HTTP+SSE transport is not offered. "
            "Use stdio or streamable-http."
        )
    raise ValueError(f"MCP_TRANSPORT={transport!r} is not supported. Use stdio or streamable-http.")


async def async_main(transport: str):
    """
    Main async function that initializes and runs the Cortex MCP Server.

    This function sets up logging, configures signal handlers for graceful shutdown,
    creates the MCP server with authentication, imports the XSIAM server module,
    and starts the server with the appropriate transport configuration.

    Args:
        transport (str): The transport mechanism for the MCP server
                              (e.g., 'stdio', 'streamable-http')

    Returns:
        None

    Raises:
        Exception: Any exception that occurs during server initialization or runtime.
    """
    config = get_config()
    setup_logging(config)
    logger.info("Starting Cortex MCP Server")

    loop = asyncio.get_running_loop()

    # Add signal handlers for SIGINT and SIGTERM for graceful shutdown
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, partial(lambda s: asyncio.create_task(shutdown(s, loop)), sig))

    # Retrieve API credentials from environment variables
    api_key = config.papi_auth_header_key
    api_key_id = config.papi_auth_id_key
    papi_url = config.papi_url_env_key
    auth_token = config.mcp_auth_token.strip()

    selected = resolve_transport(transport)
    check_http_transport_security(config, selected)
    check_write_confirmation(config, selected)
    check_tool_controls(config)

    mcp = await initialize_mcp_server(api_key, api_key_id, papi_url, auth_token)

    # Start server with appropriate transport configuration
    if selected == "stdio":
        await mcp.run_async(transport="stdio")
        return

    # Stateless Streamable HTTP: the handler mints no session id and opens no
    # standalone GET SSE stream. PortkeySessionAdapter, in front of that
    # endpoint, stores Mcp-Session-Id for Portkey. Hosts default to loopback
    # so an Origin that matches a foreign Host is not treated as same-origin.
    await mcp.run_http_async(
        transport="streamable-http",
        host=config.mcp_host,
        port=config.mcp_port,
        path=config.mcp_path,
        stateless_http=True,
        host_origin_protection=True,
        allowed_hosts=csv_list(config.mcp_allowed_hosts),
        allowed_origins=csv_list(config.mcp_allowed_origins),
        middleware=streamable_http_middleware(config.mcp_path, mcp, auth_token),
    )


def openapi_route_map(route, mcp_type):
    """Hide binary exports, then hide non-read catalog tools unless their flags are set.

    Playbook, script, and incident-performance exports return zip or gzip.
    Handwritten tools own those operation ids, so the catalog copies are excluded
    before the side-effect class is considered. Read tools stay registered. A
    route with no ``x-cortex-mcp-side-effect`` class is not treated as read-only.
    Secret tools also require ``MCP_SECRET_TOOLS_ENABLED``. ``mcp_type`` is the
    FastMCP assignment; this function excludes the route or leaves that
    assignment unchanged.
    """
    del mcp_type
    if getattr(route, "operation_id", None) in BINARY_EXPORT_OPERATION_IDS:
        return MCPType.EXCLUDE
    if catalog_tool_enabled(side_effect_from_route(route), getattr(route, "operation_id", None)):
        return None
    return MCPType.EXCLUDE


async def initialize_mcp_server(api_key: str, api_key_id: str, papi_url: str, auth_token: str = "") -> FastMCP:
    # Create MCP server instance with authentication
    mcp = create_mcp_server(api_key, api_key_id, auth_token)
    config = get_config()
    # FastMCP runs the first middleware added first. The rate limit returns an
    # isError tool result with the JSON envelope and does not count tools/list.
    # The envelope is outside validation and write confirmation so a refusal or
    # a schema failure is enveloped the same way as a tool result. Formatting
    # guidance is the server instructions field, not a field on each result,
    # unless MCP_INLINE_FORMATTING_INSTRUCTIONS is set.
    mcp.add_middleware(
        ToolCallRateLimitMiddleware(
            max_requests_per_second=config.tool_calls_per_second,
            burst_capacity=config.tool_call_burst,
            global_limit=True,
        )
    )
    mcp.add_middleware(ResponseEnvelopeMiddleware())
    # Inside the envelope so a deadline failure is still a JSON tool result.
    # The HTTP client uses the same budget for retries. The backstop here
    # cancels a call that is still running when CORTEX_MCP_CALL_DEADLINE_S elapses.
    mcp.add_middleware(ToolCallDeadlineMiddleware())
    mcp.add_middleware(JsonSchemaInputMiddleware())
    mcp.add_middleware(WriteConfirmationMiddleware())

    # Discover mcp components from modules
    discover_and_register_modules(mcp)

    # Discover mcp components from openapi specs and import them
    spec = bundle_openapi_from_folders()
    # Per-attempt timeout is CORTEX_MCP_TIMEOUT_S. The call deadline caps it.
    open_api_mcp = FastMCP.from_openapi(
        spec,
        PAPIClient(
            get_papi_url(papi_url),
            api_key,
            api_key_id,
            key_type=get_config().papi_key_type,
            timeout=get_config().cortex_timeout_s,
        ),
        route_map_fn=openapi_route_map,
        mcp_component_fn=annotate_openapi_component,
        strict_input_validation=True,
        version=__version__,
    )
    mcp.mount(open_api_mcp)

    return mcp


def main():
    """
    Entry point for the Cortex MCP Server application.

    This function serves as the main entry point that wraps the async main function
    in an asyncio.run() call. It handles top-level exception catching and ensures
    proper cleanup and logging during shutdown.

    Returns:
        None

    Side Effects:
        - Starts the asyncio event loop
        - Logs server startup and shutdown events
        - Handles exceptions and ensures graceful shutdown
        - Exits with status 1 when the server fails
    """
    try:
        asyncio.run(async_main(get_config().mcp_transport))
    except Exception as e:
        logger.exception(f"Main loop stopped: {e}")
        sys.exit(1)
    finally:
        logger.info("Cortex MCP Server has shut down.")


if __name__ == "__main__":
    main()
