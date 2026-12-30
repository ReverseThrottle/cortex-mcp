import pytest
from pydantic import ValidationError

from config.config import Settings

_NAMES = (
    "MCP_WRITE_CONFIRMATION",
    "MCP_ELICITATION_ENABLED",
    "MCP_TOOLS_ALLOW",
    "MCP_TOOLS_DENY",
    "MCP_MAX_RESPONSE_BYTES",
    "MCP_TOOL_CALLS_PER_SECOND",
    "MCP_TOOL_CALL_BURST",
    "CORTEX_MCP_MAX_RETRIES",
    "CORTEX_MCP_RESPONSE_ERROR_MAX_SIZE",
    "CORTEX_MCP_TIMEOUT_S",
    "CORTEX_MCP_CALL_DEADLINE_S",
)


@pytest.fixture
def clean_env(monkeypatch):
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize(
    ("mode", "legacy", "expected"),
    [
        (None, None, "client"),
        (None, "false", "client"),
        (None, "true", "require"),
        ("client", "true", "client"),
        ("require", "false", "require"),
        ("Elicit", None, "elicit"),
        (" require ", None, "require"),
        ("", None, "client"),
        ("", "true", "require"),
    ],
)
def test_effective_write_confirmation(clean_env, mode, legacy, expected):
    if mode is not None:
        clean_env.setenv("MCP_WRITE_CONFIRMATION", mode)
    if legacy is not None:
        clean_env.setenv("MCP_ELICITATION_ENABLED", legacy)
    assert Settings().effective_write_confirmation == expected


def test_unknown_mode_is_rejected(clean_env):
    clean_env.setenv("MCP_WRITE_CONFIRMATION", "sometimes")
    with pytest.raises(ValidationError):
        Settings()


def test_deprecated_variable_is_detectable_even_when_false(clean_env):
    assert "elicitation_enabled" not in Settings().model_fields_set
    clean_env.setenv("MCP_ELICITATION_ENABLED", "false")
    assert "elicitation_enabled" in Settings().model_fields_set


def test_tool_lists_are_trimmed_sets(clean_env):
    clean_env.setenv("MCP_TOOLS_ALLOW", " update_case, run_xql_query ,,")
    clean_env.setenv("MCP_TOOLS_DENY", "post_lists_delete")
    settings = Settings()
    assert settings.tools_allow_set == frozenset({"update_case", "run_xql_query"})
    assert settings.tools_deny_set == frozenset({"post_lists_delete"})


def test_tool_lists_default_to_empty(clean_env):
    settings = Settings()
    assert settings.tools_allow_set == frozenset()
    assert settings.tools_deny_set == frozenset()


@pytest.mark.parametrize(
    ("env_var", "bad_value"),
    [
        ("MCP_MAX_RESPONSE_BYTES", "0"),
        ("MCP_MAX_RESPONSE_BYTES", "-1"),
        ("MCP_TOOL_CALL_BURST", "0"),
        ("MCP_TOOL_CALL_BURST", "-5"),
        ("CORTEX_MCP_RESPONSE_ERROR_MAX_SIZE", "0"),
        ("CORTEX_MCP_RESPONSE_ERROR_MAX_SIZE", "-10"),
        ("CORTEX_MCP_MAX_RETRIES", "-1"),
        ("MCP_TOOL_CALLS_PER_SECOND", "0"),
        ("MCP_TOOL_CALLS_PER_SECOND", "-1.5"),
        ("MCP_TOOL_CALLS_PER_SECOND", "nan"),
        ("MCP_TOOL_CALLS_PER_SECOND", "inf"),
        ("MCP_TOOL_CALLS_PER_SECOND", "-inf"),
        ("CORTEX_MCP_TIMEOUT_S", "0"),
        ("CORTEX_MCP_TIMEOUT_S", "-1"),
        ("CORTEX_MCP_TIMEOUT_S", "nan"),
        ("CORTEX_MCP_TIMEOUT_S", "inf"),
        ("CORTEX_MCP_TIMEOUT_S", "-inf"),
        ("CORTEX_MCP_CALL_DEADLINE_S", "0"),
        ("CORTEX_MCP_CALL_DEADLINE_S", "-1"),
        ("CORTEX_MCP_CALL_DEADLINE_S", "nan"),
        ("CORTEX_MCP_CALL_DEADLINE_S", "inf"),
        ("CORTEX_MCP_CALL_DEADLINE_S", "-inf"),
    ],
)
def test_limit_settings_reject_out_of_range_and_non_finite_values(clean_env, env_var, bad_value):
    clean_env.setenv(env_var, bad_value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_limit_settings_accept_valid_bounds(clean_env):
    clean_env.setenv("MCP_MAX_RESPONSE_BYTES", "1024")
    clean_env.setenv("MCP_TOOL_CALLS_PER_SECOND", "0.5")
    clean_env.setenv("MCP_TOOL_CALL_BURST", "1")
    clean_env.setenv("CORTEX_MCP_MAX_RETRIES", "0")
    clean_env.setenv("CORTEX_MCP_RESPONSE_ERROR_MAX_SIZE", "1")
    clean_env.setenv("CORTEX_MCP_TIMEOUT_S", "0.5")
    clean_env.setenv("CORTEX_MCP_CALL_DEADLINE_S", "1.0")

    settings = Settings(_env_file=None)
    assert settings.mcp_max_response_bytes == 1024
    assert settings.tool_calls_per_second == 0.5
    assert settings.tool_call_burst == 1
    assert settings.max_retries == 0
    assert settings.http_response_error_message_max_size == 1
    assert settings.cortex_timeout_s == 0.5
    assert settings.cortex_call_deadline_s == 1.0
