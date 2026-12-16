"""Regression checks for GCP Terraform, pricing, and region evidence."""

from __future__ import annotations

import pytest
from cloudwright.catalog import Catalog
from cloudwright.cost import CostEngine
from cloudwright.design_constraints import DesignOptions, assess_design
from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
from cloudwright.exporter.terraform import render
from cloudwright.parsing import _parse_arch_spec
from cloudwright.spec import ArchSpec, Component, Constraints
from cloudwright.validator import Validator


def test_export_treats_instance_sku_as_a_literal_string():
    spec = ArchSpec(
        name="Quoted input",
        provider="gcp",
        region="us-central1",
        components=[
            Component(
                id="vm",
                label="VM",
                provider="gcp",
                service="compute_engine",
                config={"instance_type": "family-${label}-%{literal}"},
            )
        ],
    )
    assert 'machine_type = "family-$${label}-%%{literal}"' in render(spec)


def test_azure_region_evidence_matches_the_resource_group():
    spec = ArchSpec(
        name="Azure regional design",
        provider="azure",
        region="westeurope",
        constraints=Constraints(regions=["westeurope"]),
        components=[Component(id="account", label="Account", provider="azure", service="storage")],
    )
    assert 'location = "West Europe"' in render(spec)
    [result] = Validator().validate(spec, compliance=["gdpr"])
    assert next(check.passed for check in result.checks if check.name == "data_residency")


def test_gdpr_recognizes_the_bigquery_eu_location():
    spec = ArchSpec(
        name="EU warehouse",
        provider="gcp",
        region="europe-west1",
        components=[
            Component(id="warehouse", label="Warehouse", provider="gcp", service="bigquery", config={"location": "EU"})
        ],
    )
    assert 'location   = "EU"' in render(spec)
    [result] = Validator().validate(spec, compliance=["gdpr"])
    assert next(check.passed for check in result.checks if check.name == "data_residency")


@pytest.mark.parametrize(
    ("service", "config", "field", "exported_location", "approved"),
    [
        ("memorystore", {}, "region", "us-central1", False),
        ("cloud_functions", {}, "location", "us-central1", False),
        ("cloud_run", {"location": "us-central1"}, "location", "us-central1", False),
        ("gke", {"location": "europe-west1-b"}, "location", "europe-west1-b", True),
        ("bigquery", {}, "location", "US", False),
        ("cloud_storage", {"region": "europe-west1"}, "location", "US", False),
    ],
)
def test_design_and_residency_account_for_exported_location(service, config, field, exported_location, approved):
    component = Component(id="resource", label="Resource", service=service, provider="gcp", config=config)
    spec = ArchSpec(
        name="GCP regional design",
        provider="gcp",
        region="europe-west1",
        constraints=Constraints(regions=["europe-west1"]),
        components=[component],
    )
    assert f'{field}="{exported_location}"' in render(spec).replace(" ", "")
    priced = assess_design(spec, DesignOptions(provider="gcp"))
    region_requirement = next(row for row in priced.metadata["requirements"] if row["name"] == "region")
    assert region_requirement["status"] == ("met" if approved else "violated")
    [gdpr] = Validator().validate(spec, compliance=["gdpr"])
    residency = next(check for check in gdpr.checks if check.name == "data_residency")
    assert residency.passed is approved
    assert residency.subjects == ([] if approved else [exported_location])


@pytest.fixture
def regional_catalog(tmp_path):
    catalog = Catalog(tmp_path / "gcp-region.db")
    with catalog._connect() as db:
        db.executemany(
            "INSERT INTO regions (id, provider_id, code, name, normalized) VALUES (?, 'gcp', ?, ?, ?)",
            [
                ("one", "europe-west1", "Europe 1", "europe"),
                ("two", "europe-west2", "Europe 2", "europe"),
                ("three", "us-central1", "US Central", "us"),
            ],
        )
        db.executemany(
            "INSERT INTO instance_types (id, provider_id, name, vcpus, memory_gb) VALUES (?, 'gcp', ?, ?, ?)",
            [("small", "e2-medium", 2, 4), ("large", "n2-standard-8", 8, 32)],
        )
        db.executemany(
            "INSERT INTO pricing (instance_type_id, region_id, price_per_hour) VALUES (?, ?, ?)",
            [("large", "one", 1.0), ("large", "two", 2.0), ("small", "two", 0.25), ("large", "three", 0.5)],
        )
        db.execute(
            "INSERT INTO managed_services (id, provider_id, service, tier_name, price_per_hour) "
            "VALUES ('db', 'gcp', 'cloud_sql', 'db-f1-micro', 1.0)"
        )
    return catalog


def test_regional_quote_follows_provider_override_and_explicit_compute_zone(regional_catalog):
    spec = ArchSpec(
        name="Google region controls",
        provider="gcp",
        region="europe-west1",
        metadata={"gcp_region": "europe-west2"},
        components=[
            Component(
                id="web",
                label="Web",
                service="compute_engine",
                provider="gcp",
                config={"machine_type": "n2-standard-8", "zone": "us-central1-b"},
            ),
            Component(
                id="db",
                label="DB",
                service="cloud_sql",
                provider="gcp",
                config={"tier": "db-f1-micro", "storage_gb": 0},
            ),
        ],
    )
    moved = spec.model_copy(update={"metadata": {"gcp_region": "europe-west1"}})
    engine = CostEngine(catalog=regional_catalog)
    european_quote = engine.estimate(moved, require_known=True)
    override_quote = engine.estimate(spec, require_known=True)
    hcl = render(spec).replace(" ", "")
    assert 'region="europe-west2"' in hcl
    assert 'zone="us-central1-b"' in hcl
    assert override_quote.region == "europe-west2"
    assert [entry.monthly for entry in european_quote.breakdown] == [365.0, 788.4]
    assert [entry.monthly for entry in override_quote.breakdown] == [365.0, 803.0]
    assert override_quote.unpriced_components == []


@pytest.mark.parametrize("legacy_alias", [None, "e2-medium"])
def test_generated_compute_price_uses_the_exported_machine_type(regional_catalog, legacy_alias):
    machine = {"machine_type": "n2-standard-8", "zone": "europe-west2-a"}
    if legacy_alias:
        machine["instance_type"] = legacy_alias
    spec = _parse_arch_spec(
        {
            "name": "Explicit compute size",
            "provider": "gcp",
            "region": "europe-west2",
            "components": [
                {"id": "web", "label": "Web", "service": "compute_engine", "provider": "gcp", "config": machine}
            ],
        },
        None,
        workload_profile="sandbox",
    )
    assert spec.components[0].config.get("instance_type") == legacy_alias
    assert 'machine_type="n2-standard-8"' in render(spec).replace(" ", "")
    assert 'machine_type="n2-standard-8"' in render_pulumi_python(spec)
    assert 'machineType: "n2-standard-8"' in render_pulumi_ts(spec)
    quote = CostEngine(catalog=regional_catalog).estimate(spec, require_known=True)
    assert quote.unpriced_components == []
    assert quote.monthly_total == 1460.0
    assert quote.breakdown[0].notes == "n2-standard-8"


def test_legacy_compute_instance_alias_remains_exportable_and_priceable(regional_catalog):
    spec = ArchSpec(
        name="Legacy GCP compute",
        provider="gcp",
        region="europe-west2",
        components=[
            Component(
                id="web",
                label="Web",
                service="compute_engine",
                provider="gcp",
                config={"instance_type": "n2-standard-8", "zone": "europe-west2-a"},
            )
        ],
    )
    assert 'machine_type="n2-standard-8"' in render(spec).replace(" ", "")
    assert 'machine_type="n2-standard-8"' in render_pulumi_python(spec)
    assert 'machineType: "n2-standard-8"' in render_pulumi_ts(spec)
    quote = CostEngine(catalog=regional_catalog).estimate(spec, require_known=True)
    assert quote.unpriced_components == []
    assert quote.monthly_total == 1460.0


def test_cloud_sql_exports_a_nondefault_legacy_instance_class_without_a_tier():
    spec = ArchSpec(
        name="Legacy Cloud SQL",
        provider="gcp",
        region="us-central1",
        components=[
            Component(
                id="db",
                label="DB",
                service="cloud_sql",
                provider="gcp",
                config={"instance_class": "db-custom-4-16384"},
            )
        ],
    )
    assert 'tier="db-custom-4-16384"' in render(spec).replace(" ", "")


@pytest.mark.parametrize(
    ("availability", "engine", "recovery"),
    [
        ("REGIONAL", "POSTGRES_15", "point_in_time_recovery_enabled"),
        ("regional", "MYSQL_8_0", "binary_log_enabled"),
        ("REGIONAL", "SQLSERVER_2019_STANDARD", "point_in_time_recovery_enabled"),
        (" ZONAL ", "POSTGRES_15", None),
        (None, "POSTGRES_15", None),
    ],
)
def test_cloud_sql_export_carries_explicit_availability(availability, engine, recovery):
    config = {"tier": "db-custom-2-7680", "database_version": engine}
    if availability is not None:
        config["availability_type"] = availability
    spec = ArchSpec(
        name="Cloud SQL availability",
        provider="gcp",
        region="us-central1",
        components=[Component(id="db", label="DB", service="cloud_sql", provider="gcp", config=config)],
    )
    hcl = render(spec)
    if availability is None:
        assert "availability_type" not in hcl
        return
    assert f'availability_type = "{availability.strip().upper()}"' in hcl
    if recovery:
        assert "backup_configuration {" in hcl and "enabled = true" in hcl
        assert f"{recovery} = true" in hcl
