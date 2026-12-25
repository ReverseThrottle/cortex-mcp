"""Guard that every Settings field is documented in README.md and .env.example (issue #54).

Config docs drifted twice before this guard existed: MCP_MAX_RESPONSE_BYTES
shipped undocumented in both files, and CORTEX_MCP_UPDATE_FOLDER was missing
from the README. The direction is Settings -> docs only: every validation
alias on ``config.config.Settings`` must appear in BOTH files. Entries in
.env.example that are explicitly not read by this server (e.g.
MCP_REQUEST_TIMEOUT_MS, a gateway/client setting) are not Settings fields and
are therefore out of scope.

The alias list is derived from the model itself, not a hand-maintained copy,
so a new Settings field cannot ship undocumented: the parametrized test below
fails naming the missing alias and the file that lacks it. Same doctrine as
the README tool-count guard in tests/test_server_registration.py (issue #48):
pin the measured source of truth against the published docs.
"""

import argparse
import re
from pathlib import Path

import pytest

import cli
from config.config import Settings

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
ENV_EXAMPLE = ROOT / ".env.example"
SRC_README = ROOT / "src" / "README.md"


def _settings_aliases() -> list[str]:
    """Every Settings field's environment-variable name, from the model itself."""
    aliases: list[str] = []
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias
        if not isinstance(alias, str):
            raise AssertionError(
                f"Settings.{name} has a non-string validation_alias ({alias!r}). "
                "Extend _settings_aliases() in tests/test_config_docs.py to resolve it "
                "so this guard keeps covering every config field."
            )
        aliases.append(alias)
    assert aliases, "Settings has no fields; the guard would pass vacuously"
    assert len(aliases) == len(set(aliases)), "duplicate validation aliases in Settings"
    return sorted(aliases)


@pytest.mark.parametrize("doc", [README, ENV_EXAMPLE], ids=["README.md", ".env.example"])
@pytest.mark.parametrize("alias", _settings_aliases())
def test_settings_alias_is_documented(alias: str, doc: Path) -> None:
    text = doc.read_text(encoding="utf-8")
    # Word boundaries so MCP_PORT cannot pass by hiding inside a longer name.
    assert re.search(rf"\b{re.escape(alias)}\b", text), (
        f"{alias} is a Settings validation alias but is missing from {doc.name}. "
        f"Document it there: add a row to the README configuration tables and an "
        f"entry (commented out if optional) to .env.example, with its default and behavior."
    )


def test_log_level_default_matches_docs() -> None:
    """Regression for #56: the presence guard above let default *values* drift.

    Settings said DEBUG while README and .env.example said INFO. Pin LOG_LEVEL's
    documented default to the model's. The CLI --log-level help text derives its
    fallback from the same Settings field, so all four surfaces share one source
    of truth.
    """
    default = Settings.model_fields["log_level"].default

    readme = README.read_text(encoding="utf-8")
    row = re.search(r"^\|\s*`LOG_LEVEL`\s*\|\s*`([^`]+)`\s*\|", readme, re.MULTILINE)
    assert row, "README.md has no LOG_LEVEL configuration-table row to check the default against"
    assert row.group(1) == default, (
        f"README.md documents LOG_LEVEL default {row.group(1)!r} but Settings.log_level "
        f"defaults to {default!r}. Make them agree (#56)."
    )

    env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
    entry = re.search(r"^LOG_LEVEL=(\S+)$", env_example, re.MULTILINE)
    assert entry, ".env.example has no active LOG_LEVEL entry to check the default against"
    assert entry.group(1) == default, (
        f".env.example sets LOG_LEVEL={entry.group(1)!r} but Settings.log_level "
        f"defaults to {default!r}. Make them agree (#56)."
    )


def test_cli_log_level_help_default_matches_docs() -> None:
    """Regression for #96: src/README.md's --log-level help text drifted from

    the Settings default the same way the top-level docs did in #56, because
    the earlier guard only read README.md and .env.example. Pin src/README.md's
    stated --log-level default to the model's too, so this surface can't drift
    silently again.
    """
    default = Settings.model_fields["log_level"].default

    src_readme = SRC_README.read_text(encoding="utf-8")
    option = re.search(r"--log-level <LEVEL>.*?default:\s*([A-Z]+)\)", src_readme)
    assert option, "src/README.md has no --log-level option description to check the default against"
    assert option.group(1) == default, (
        f"src/README.md documents --log-level default {option.group(1)!r} but Settings.log_level "
        f"defaults to {default!r}. Make them agree (#96)."
    )


def _cli_flags() -> list[tuple[str, str]]:
    """Every --flag registered per subcommand, from the parser src/cli.py builds."""
    parser = argparse.ArgumentParser(prog="mcp_cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    cli.setup_commands(subparsers)
    assert {"start", "update"} <= set(
        subparsers.choices
    ), f"setup_commands() no longer registers the expected subcommands: {sorted(subparsers.choices)}"
    flags: list[tuple[str, str]] = []
    for command, subparser in subparsers.choices.items():
        for action in subparser._actions:
            if isinstance(action, argparse._HelpAction):
                continue
            flags.extend((command, option) for option in action.option_strings)
    assert flags, "src/cli.py exposes no subcommand flags; the guard would pass vacuously"
    return sorted(flags)


_CLI_FLAGS = _cli_flags()


@pytest.mark.parametrize(
    ("command", "flag"),
    _CLI_FLAGS,
    ids=[f"{command} {flag}" for command, flag in _CLI_FLAGS],
)
def test_cli_flag_is_documented(command: str, flag: str) -> None:
    """Regression for #146: src/README.md omitted --key-type, which src/cli.py
    registers on both start and update.

    Derive the flag list from the parser setup_commands() builds so a new CLI
    flag cannot ship undocumented in src/README.md again.
    """
    src_readme = SRC_README.read_text(encoding="utf-8")
    assert re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", src_readme), (
        f"src/cli.py registers {flag} on the {command} subcommand but src/README.md "
        f"does not mention it. Document {flag} in src/README.md's {command} options "
        f"and its environment-variable fallback, if any."
    )
