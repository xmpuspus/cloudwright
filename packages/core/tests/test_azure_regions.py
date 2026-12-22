"""An Azure design keeps its region in each export and in its estimate."""

from cloudwright.cost import CostEngine
from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
from cloudwright.exporter.terraform import render
from cloudwright.spec import ArchSpec, Component

# Design region, exported region, Terraform location. Terraform keeps the text it had for the catalog regions.
_CASES = [
    ("northeurope", "northeurope", "northeurope"),
    ("eastus2", "eastus2", "eastus2"),
    ("uksouth", "uksouth", "uksouth"),
    ("westeurope", "westeurope", "West Europe"),
    ("us-east-1", "eastus", "East US"),
    ("europe-west4", "eastus", "East US"),
    ("global", "eastus", "East US"),
    ("auto", "eastus", "East US"),
    ("europe", "eastus", "East US"),
    ("us", "eastus", "East US"),
    ("multiregion", "eastus", "East US"),
]


def _spec(region):
    vm = Component(
        id="vm", label="VM", provider="azure", service="virtual_machines", config={"vm_size": "Standard_D4s_v5"}
    )
    return ArchSpec(name="Azure region", provider="azure", region=region, components=[vm])


def test_terraform_exports_the_azure_region_of_the_design():
    for region, _, location in _CASES:
        assert f'location="{location}"'.replace(" ", "") in render(_spec(region)).replace(" ", ""), region


def test_pulumi_python_exports_the_azure_region_of_the_design():
    for region, exported, _ in _CASES:
        assert f'ResourceGroup("rg-cloudwright", location="{exported}")' in render_pulumi_python(_spec(region)), region


def test_pulumi_typescript_exports_the_azure_region_of_the_design():
    for region, exported, _ in _CASES:
        assert f'  location: "{exported}",' in render_pulumi_ts(_spec(region)), region


def test_quote_shows_the_exported_region_and_says_which_one_has_no_catalog_prices():
    for region, exported, _ in _CASES:
        quote = CostEngine().estimate(_spec(region), require_known=True)

        assert quote.region == exported, region
        detail = quote.pricing_confidence_detail
        if exported in {"eastus", "westeurope"}:
            assert "no catalog prices" not in detail, region
        else:
            assert (quote.breakdown[0].confidence, quote.breakdown[0].estimated) == ("low", True), region
            assert quote.pricing_confidence == "low", region
            assert f"no catalog prices for {region}" in detail
