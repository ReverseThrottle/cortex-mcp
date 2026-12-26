"""Guard the custom-tool Python docs against _add_tool's mandatory side-effect class (#158)."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from fastmcp import FastMCP

from pkg.tool_classification import HANDWRITTEN_SIDE_EFFECTS
from usecase.module_util import (
    _discover_modules_in_directory,
    _load_base_module_classes,
)

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
USECASE_README = ROOT / "src" / "usecase" / "README.md"

SIDE_EFFECT_REQUIREMENT = (
    "`_add_tool` requires a side-effect class. Pass `side_effect=` with one of `read` (read-only lookup), "
    "`action` (starts a Cortex action), `write` (changes tenant state), or `secret` (returns secret or "
    "credential material). The class decides registration, the MCP annotations published to clients, and "
    "whether write confirmation is required; a missing class fails closed — the module is skipped with only "
    "a startup log line and the tool is not registered. Builtin tool names are pre-registered in "
    "`HANDWRITTEN_SIDE_EFFECTS`, so builtin modules can omit `side_effect=`, but a custom tool must pass it."
)


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _documented_python_example() -> str:
    text = README.read_text(encoding="utf-8")
    section = text.split("## Extending with custom tools", 1)[1].split("### OpenAPI spec", 1)[0]
    blocks = re.findall(r"```python\n(.*?)```", section, flags=re.DOTALL)
    assert len(blocks) == 1, "README custom-tool Python section should contain exactly one Python example"
    return blocks[0]


@pytest.mark.parametrize("doc", [README, USECASE_README], ids=["README.md", "src/usecase/README.md"])
def test_docs_state_the_side_effect_requirement_identically(doc: Path):
    text = _normalized(doc.read_text(encoding="utf-8"))
    assert _normalized(SIDE_EFFECT_REQUIREMENT) in text, (
        f"{doc.relative_to(ROOT)} drifted from the shared _add_tool side-effect requirement; "
        "update both README.md and src/usecase/README.md together."
    )


@pytest.mark.asyncio
async def test_documented_python_example_registers_its_tool(tmp_path: Path):
    snippet = _documented_python_example()
    assert "side_effect=" in snippet
    # A fresh custom name is not pre-registered, so side_effect= is what registers it.
    assert "my_custom_tool" not in HANDWRITTEN_SIDE_EFFECTS

    path = tmp_path / "my_tool.py"
    path.write_text(snippet, encoding="utf-8")
    classes = _load_base_module_classes(path)
    assert [cls.__name__ for cls in classes] == ["MyToolModule"]

    server = FastMCP("doc-example")
    module = classes[0](server)
    module.register_tools()
    module.register_resources()

    tools = {tool.name: tool for tool in await server.list_tools()}
    assert "my_custom_tool" in tools
    assert tools["my_custom_tool"].annotations.read_only_hint is True
    assert tools["my_custom_tool"].annotations.destructive_hint is False


@pytest.mark.asyncio
async def test_custom_module_without_side_effect_is_skipped_and_with_it_registers(tmp_path: Path, caplog):
    tool_name = "custom_doc_probe_tool"
    assert tool_name not in HANDWRITTEN_SIDE_EFFECTS
    template = """
from usecase.base_module import BaseModule


def {tool_name}() -> str:
    \"\"\"Probe tool.\"\"\"
    return "{{}}"


class ProbeModule(BaseModule):
    def register_tools(self):
        self._add_tool({tool_name}{argument})

    def register_resources(self):
        pass
"""

    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    (missing_dir / "missing_tool.py").write_text(
        template.format(tool_name=tool_name, argument=""),
        encoding="utf-8",
    )
    missing_server = FastMCP("missing")
    with caplog.at_level(logging.ERROR):
        discovered = _discover_modules_in_directory(missing_dir, missing_server)
    assert discovered == []
    assert await missing_server.list_tools() == []
    assert any(
        tool_name in record.getMessage() and "has no SideEffect" in record.getMessage() for record in caplog.records
    ), "the discovery loop should log why the unclassified custom module was skipped"

    declared_dir = tmp_path / "declared"
    declared_dir.mkdir()
    (declared_dir / "declared_tool.py").write_text(
        template.format(tool_name=tool_name, argument=', side_effect="read"'),
        encoding="utf-8",
    )
    declared_server = FastMCP("declared")
    discovered = _discover_modules_in_directory(declared_dir, declared_server)
    assert len(discovered) == 1
    tools = {tool.name: tool for tool in await declared_server.list_tools()}
    assert tool_name in tools
    assert tools[tool_name].annotations.read_only_hint is True
