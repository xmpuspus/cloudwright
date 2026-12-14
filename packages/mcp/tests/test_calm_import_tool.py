import base64
import json
from pathlib import Path

FIXTURES = Path(__file__).parents[2] / "core/tests/fixtures/calm-import"


def test_calm_import_tool_returns_recoverable_original_and_selection(register_tools, monkeypatch):
    from cloudwright_mcp.tools import export

    monkeypatch.setenv("CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP", str(FIXTURES / "mapping.json"))
    original = (FIXTURES / "signup.architecture.json").read_bytes()
    tool = register_tools(export)["import_calm_architecture"]
    result = tool(
        base64.b64encode(original).decode(),
        filename="signup.architecture.json",
        mapping=json.loads((FIXTURES / "sku-map.json").read_bytes()),
        node_ids=["attendees", "attendees-store"],
    )
    assert "error" not in result
    assert base64.b64decode(result["original_base64"]) == original
    assert len(result["spec"]["components"]) == 2
    assert len(result["report"]["nodes"]) == 5
    assert [node["status"] for node in result["report"]["nodes"]].count("excluded") == 3
