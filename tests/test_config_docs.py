"""Guards that keep Settings and its documentation honest (issues #54, #56, #162).

Config docs drifted before these guards existed: MCP_MAX_RESPONSE_BYTES
shipped undocumented in both files, CORTEX_MCP_UPDATE_FOLDER was missing
from the README, and LOG_LEVEL's documented default disagreed with the model.
The Settings -> docs direction is pinned below: every validation alias on
``config.config.Settings`` must appear in BOTH files. Entries in .env.example
that are explicitly not read by this server (e.g. MCP_REQUEST_TIMEOUT_MS, a
gateway/client setting) are not Settings fields and are therefore out of
scope.

Issue #162 added the opposite direction: a documented Settings field that no
code reads is also a lie. test_settings_field_has_a_source_consumer requires
every field to be read from non-config src code, directly (``config.log_level``)
or through a Settings @property derived from it (``config.tools_allow_set``).

The alias list is derived from the model itself, not a hand-maintained copy,
so a new Settings field cannot ship undocumented or unread: the parametrized
tests below fail naming the offending field/alias and the file that lacks it.
Same doctrine as the README tool-count guard in
tests/test_server_registration.py (issue #48): pin the measured source of
truth against the published docs.
"""

import argparse
import ast
import re
import sys
from functools import cache
from pathlib import Path

import pytest

import cli
from config.config import Settings
from usecase.custom_components import xql_query

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
ENV_EXAMPLE = ROOT / ".env.example"
SRC_README = ROOT / "src" / "README.md"
SRC = ROOT / "src"
CONFIG_MODULE = SRC / "config" / "config.py"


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


def test_xql_troubleshooting_poll_cap_matches_code() -> None:
    """Regression for #144: the troubleshooting bullet claimed 30 s (15 × 2 s) while the
    poll loop runs _MAX_POLL_ATTEMPTS × _POLL_INTERVAL_SECONDS (60 × 2 s = 120 s), and a
    normal tools/call is stopped earlier by cortex_call_deadline_s. Derive the expected
    numbers from the code so the bullet cannot drift silently again.
    """
    attempts = xql_query._MAX_POLL_ATTEMPTS
    interval_s = xql_query._POLL_INTERVAL_SECONDS
    poll_cap_s = attempts * interval_s
    deadline_s = Settings.model_fields["cortex_call_deadline_s"].default

    readme = README.read_text(encoding="utf-8")
    bullet = re.search(r"^\*\*XQL query times out\*\* — (.+)$", readme, re.MULTILINE)
    assert bullet, "README.md has no 'XQL query times out' troubleshooting bullet to guard"
    text = bullet.group(1)

    expected_poll = f"polls up to {poll_cap_s} seconds ({attempts} attempts × {interval_s} s)"
    assert expected_poll in text, (
        f"README.md troubleshooting says {text!r} but xql_query polls "
        f"{attempts} × {interval_s} s = {poll_cap_s} s (#144)."
    )

    expected_deadline = f"`CORTEX_MCP_CALL_DEADLINE_S` (default {deadline_s:g} s)"
    assert expected_deadline in text, (
        f"README.md troubleshooting must name {expected_deadline} as the effective tools/call "
        f"bound (Settings.cortex_call_deadline_s default is {deadline_s:g}) (#144)."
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


def _cli_command_section(src_readme: str, command: str) -> str:
    """Return the ``### <command>`` section body from ``src/README.md``.

    Stops at the next ``## `` or ``### `` heading (or EOF) so flags documented
    under another subcommand—or in later top-level sections such as Usage
    Examples—cannot satisfy this subcommand's guard.
    """
    match = re.search(
        rf"^### {re.escape(command)}[ \t]*(?:\r?\n|\Z)(.*?)(?=^#{{2,3}} |\Z)",
        src_readme,
        re.MULTILINE | re.DOTALL,
    )
    assert match, (
        f"src/README.md has no '### {command}' section to check CLI flags against. "
        f"Add a '### {command}' section under Commands in src/README.md, or update "
        f"_cli_command_section() in tests/test_config_docs.py if src/README.md was "
        f"restructured (for example, consolidating shared options into a shared block)."
    )
    return match.group(1)


_CLI_FLAGS = _cli_flags()


@pytest.mark.parametrize(
    ("command", "flag"),
    _CLI_FLAGS,
    ids=[f"{command} {flag}" for command, flag in _CLI_FLAGS],
)
def test_cli_flag_is_documented(command: str, flag: str) -> None:
    """Regression for #146: src/README.md omitted --key-type, which src/cli.py
    registers on both start and update.

    Derive the flag list from the parser setup_commands() builds and scope the
    check to each subcommand's ``### <command>`` section so a flag dropped from
    one subcommand cannot pass by still appearing elsewhere in src/README.md.
    """
    src_readme = SRC_README.read_text(encoding="utf-8")
    section = _cli_command_section(src_readme, command)
    assert re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", section), (
        f"src/cli.py registers {flag} on the {command} subcommand but src/README.md's "
        f"'### {command}' section does not mention it. Document {flag} under "
        f"'### {command}' in src/README.md and note its environment-variable fallback, if any."
    )


def test_cli_flag_guard_scopes_to_subcommand_section(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Guard against reverting to a file-global search: a flag documented under
    another subcommand (or a later top-level section) must not satisfy this one.
    """
    fake_readme = tmp_path / "README.md"
    fake_readme.write_text(
        "## Commands\n\n"
        "### start\n"
        "- `--key-type <TYPE>`: API key type\n\n"
        "### update\n"
        "- `--folder <PATH>`: Content folder\n\n"
        "## Usage Examples\n\n"
        "python src/cli.py update --key-type advanced\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "SRC_README", fake_readme)

    # Present in start's own section.
    test_cli_flag_is_documented("start", "--key-type")

    # Present in start and Usage Examples, but missing from update's section.
    with pytest.raises(AssertionError) as missing_in_update:
        test_cli_flag_is_documented("update", "--key-type")
    update_message = str(missing_in_update.value)
    assert "--key-type" in update_message
    assert "update" in update_message
    assert "src/README.md" in update_message

    # Present in update, but missing from start's section.
    with pytest.raises(AssertionError) as missing_in_start:
        test_cli_flag_is_documented("start", "--folder")
    start_message = str(missing_in_start.value)
    assert "--folder" in start_message
    assert "start" in start_message
    assert "src/README.md" in start_message

    # Boundary check: --key must not match --key-type in the same section.
    with pytest.raises(AssertionError):
        test_cli_flag_is_documented("start", "--key")

    # Missing heading gives an actionable failure naming the command and file.
    with pytest.raises(AssertionError) as missing_section:
        test_cli_flag_is_documented("deploy", "--key-type")
    section_message = str(missing_section.value)
    assert "deploy" in section_message
    assert "src/README.md" in section_message


def _github_slug(heading: str) -> str:
    """GitHub-style heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    slug = re.sub(r"[^\w -]", "", heading.strip().lower())
    return slug.replace(" ", "-")


def test_src_readme_toc_anchors_resolve() -> None:
    """Regression for #151: src/README.md's TOC linked to a nonexistent #installation.

    Every anchor in the Table of Contents must match a heading in the same file,
    so a section that is renamed or removed cannot leave a dead TOC link behind.
    """
    text = SRC_README.read_text(encoding="utf-8")
    toc = re.search(r"^## Table of Contents\s*$(.*?)(?=^## )", text, re.MULTILINE | re.DOTALL)
    assert toc, "src/README.md has no Table of Contents section"
    anchors = re.findall(r"\]\(#([^)]+)\)", toc.group(1))
    assert anchors, "src/README.md Table of Contents has no anchor links"

    headings = re.findall(r"^#{1,6}\s+(.+?)\s*#*\s*$", text, re.MULTILINE)
    slugs = {_github_slug(heading) for heading in headings}
    dead = [anchor for anchor in anchors if anchor not in slugs]
    assert not dead, (
        f"src/README.md Table of Contents links to anchors with no matching heading: {dead}. "
        f"Add the heading or drop the TOC line (#151). Headings available: {sorted(slugs)}"
    )


@cache
def _attribute_reads_in_source() -> frozenset[str]:
    """Every attribute name read by a non-config module under src/.

    AST attribute reads, not a text grep: a field named only in a comment or
    docstring is not a consumer.
    """
    attrs: set[str] = set()
    modules = 0
    for path in sorted(SRC.rglob("*.py")):
        if path == CONFIG_MODULE:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        modules += 1
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                attrs.add(node.attr)
    assert modules, "no non-config source modules scanned; the guard would pass vacuously"
    assert attrs, "no attribute reads found in non-config source; the guard would pass vacuously"
    return frozenset(attrs)


@cache
def _settings_property_refs() -> dict[str, frozenset[str]]:
    """Each Settings @property name -> the ``self.<name>`` reads in its body.

    A field can be consumed through a derived property: ``tools_allow`` is read
    only by ``tools_allow_set``, and non-config code reads
    ``config.tools_allow_set``. A literal field-name grep would wrongly call
    ``tools_allow`` dead.
    """
    tree = ast.parse(CONFIG_MODULE.read_text(encoding="utf-8"))
    refs: dict[str, frozenset[str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "Settings"):
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(isinstance(d, ast.Name) and d.id == "property" for d in item.decorator_list):
                continue
            refs[item.name] = frozenset(
                sub.attr
                for sub in ast.walk(item)
                if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == "self"
            )
    return refs


def _consumer_tokens(field: str, property_refs: dict[str, frozenset[str]]) -> frozenset[str]:
    """The field name plus every Settings @property that reads it, transitively."""
    tokens = {field}
    changed = True
    while changed:
        changed = False
        for name, refs in property_refs.items():
            if name not in tokens and refs & tokens:
                tokens.add(name)
                changed = True
    return frozenset(tokens)


@pytest.mark.parametrize("field", sorted(Settings.model_fields))
def test_settings_field_has_a_source_consumer(field: str) -> None:
    """Regression for #162: Settings fields that no code reads.

    test_settings_alias_is_documented pins Settings -> docs, so an undocumented
    field fails. It could not catch the reverse: a field documented in
    README.md and .env.example that no code reads. That is how
    MAX_OBJECTS_TO_RETRIEVE and LOG_ENABLE_UVICORN_ACCESS_LOGS shipped from
    v1.0.2 until #162. Require a read in non-config src code, either directly
    (``config.log_level``) or through a Settings property derived from the
    field (``config.tools_allow_set``).
    """
    tokens = _consumer_tokens(field, _settings_property_refs())
    if tokens & _attribute_reads_in_source():
        return
    alias = Settings.model_fields[field].validation_alias
    pytest.fail(
        f"Settings.{field} (alias {alias}) has no consumer in non-config src code "
        f"(looked for {sorted(tokens)}). Wire the field into the code that should read it, "
        f"or delete the field, its README row, and its .env.example entry (#162)."
    )


def test_cli_update_help_names_the_configured_default_folder(monkeypatch) -> None:
    """Regression for #150: the update command and its --folder help named a

    nonexistent ``remote_tools`` folder while the actual configured default is
    ``src/usecase/remote_components``. Pin both help surfaces to the Settings
    default so the name cannot drift from the folder the updater actually uses.
    """
    monkeypatch.delenv("CORTEX_MCP_UPDATE_FOLDER", raising=False)
    monkeypatch.setattr(cli, "config", Settings())

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    cli.setup_commands(subparsers)
    update = subparsers.choices["update"]

    default_folder = Settings.model_fields["update_folder"].default
    # argparse wraps long help text mid-path, so strip all whitespace before pinning.
    listing_help = re.sub(r"\s+", "", parser.format_help())
    update_help = re.sub(r"\s+", "", update.format_help())
    assert Path(default_folder).name in listing_help
    assert default_folder in update_help
    assert "remote_tools" not in listing_help
    assert "remote_tools" not in update_help
