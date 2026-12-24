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

import ast
import re
from functools import cache
from pathlib import Path

import pytest

from config.config import Settings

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
