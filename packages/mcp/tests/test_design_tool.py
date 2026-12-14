from types import SimpleNamespace

from cloudwright.spec import ArchSpec
from cloudwright_mcp.tools import design


def test_mcp_design_uses_the_selected_providers_default_region(register_tools, monkeypatch):
    def generate(description, *, constraints, provider):
        assert provider == "gcp"
        assert constraints.regions == ["us-central1"]
        return ArchSpec(
            name="Example",
            provider=provider,
            region=constraints.regions[0],
            metadata={"requirements": []},
        )

    monkeypatch.setattr("cloudwright.architect.Architect", lambda: SimpleNamespace(design=generate))
    tool = register_tools(design)["design_architecture"]
    assert tool(description="Design an example", provider="gcp")["region"] == "us-central1"
