"""Shared helpers for Cortex MCP end-to-end tests."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

E2E_OPT_IN_ENV = "CORTEX_MCP_E2E"
REQUIRED_E2E_ENV_VARS = (
    "CORTEX_MCP_PAPI_URL",
    "CORTEX_MCP_PAPI_AUTH_ID",
    "CORTEX_MCP_PAPI_AUTH_HEADER",
)
_TRUTHY = frozenset({"1", "true", "yes"})


@dataclass(frozen=True)
class E2EConfig:
    """Validated credentials and key type for live/sandbox Cortex E2E runs."""

    papi_url: str
    api_key_id: str
    api_key_secret: str
    key_type: Literal["standard", "advanced"] = "standard"


def load_e2e_config(env: Mapping[str, str] | None = None) -> tuple[E2EConfig | None, str | None]:
    """Return ``(E2EConfig, None)`` when live E2E tests are enabled and configured.

    Otherwise return ``(None, skip_reason)``. Requiring ``CORTEX_MCP_E2E=1``
    prevents local ``pytest`` runs from hitting a developer's ``.env`` tenant
    by accident.
    """
    source = os.environ if env is None else env
    opt_in = source.get(E2E_OPT_IN_ENV, "").strip().lower()
    if opt_in not in _TRUTHY:
        return (
            None,
            f"Live Cortex E2E tests are opt-in; set {E2E_OPT_IN_ENV}=1 with tenant credentials to run.",
        )

    missing = [name for name in REQUIRED_E2E_ENV_VARS if not source.get(name, "").strip()]
    if missing:
        return (
            None,
            "Missing required Cortex E2E environment variables: " + ", ".join(missing),
        )

    raw_key_type = source.get("CORTEX_MCP_PAPI_KEY_TYPE", "standard").strip().lower() or "standard"
    if raw_key_type not in {"standard", "advanced"}:
        raise ValueError(f"Unsupported CORTEX_MCP_PAPI_KEY_TYPE={raw_key_type!r}; expected 'standard' or 'advanced'.")
    key_type: Literal["standard", "advanced"] = "advanced" if raw_key_type == "advanced" else "standard"

    return (
        E2EConfig(
            papi_url=source["CORTEX_MCP_PAPI_URL"].strip(),
            api_key_id=source["CORTEX_MCP_PAPI_AUTH_ID"].strip(),
            api_key_secret=source["CORTEX_MCP_PAPI_AUTH_HEADER"].strip(),
            key_type=key_type,
        ),
        None,
    )


def parse_tool_json(result: Any) -> dict[str, Any]:
    """Decode the JSON object returned by a FastMCP ``call_tool_mcp`` result."""
    assert result.content, "Expected at least one content block in MCP tool result"
    text = getattr(result.content[0], "text", None)
    assert isinstance(text, str) and text.strip(), "Expected non-empty text content in MCP tool result"
    parsed = json.loads(text)
    assert isinstance(parsed, dict), f"Expected JSON object in MCP tool result, got {type(parsed).__name__}"
    return parsed


def parse_streamable_http_result(response: Any) -> dict[str, Any]:
    """Extract the JSON-RPC ``result`` object from a Streamable HTTP response."""
    content_type = response.headers.get("content-type", "")
    messages: list[dict[str, Any]] = []
    if "text/event-stream" in content_type:
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if data:
                messages.append(json.loads(data))
    elif response.content:
        body = response.json()
        if isinstance(body, dict):
            messages.append(body)

    for message in messages:
        result = message.get("result")
        if isinstance(result, dict):
            return result
    raise AssertionError(f"Expected JSON-RPC result in Streamable HTTP response, got: {response.text!r}")
