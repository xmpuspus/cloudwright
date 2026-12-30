"""Regression checks for GCP Terraform, pricing, and region evidence."""

from __future__ import annotations

import pytest
from cloudwright.catalog import Catalog
from cloudwright.change_review import review_change
from cloudwright.cost import CostEngine
from cloudwright.deployment_regions import gcp_resource_location
from cloudwright.design_constraints import DesignOptions, assess_design
from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
from cloudwright.exporter.terraform import render
from cloudwright.parsing import _parse_arch_spec
from cloudwright.spec import ArchSpec, Component, Constraints
from cloudwright.validator import Validator


@pytest.mark.parametrize("storage_gb", [0, 20, 1000])
def test_cloud_sql_prices_and_exports_initial_disk_storage(storage_gb):
    config = {"tier": "db-f1-micro", "storage_gb": storage_gb}
    spec = ArchSpec(
        name="Cloud SQL storage",
        provider="gcp",
        region="us-central1",
        components=[Component(id="db", provider="gcp", service="cloud_sql", label="Database", config=config)],
    )
    engine = CostEngine()
    quote = engine.estimate(spec, require_known=True)
    spec.components[0].config = {**config, "storage_gb": 0}
    compute_only = engine.estimate(spec, require_known=True)
    assert quote.monthly_total - compute_only.monthly_total == pytest.approx(storage_gb * 0.17)
    spec.components[0].config = config
    terraform = render(spec)
    python = render_pulumi_python(spec)
    typescript = render_pulumi_ts(spec)
    if storage_gb:
        assert f"disk_size = {storage_gb}" in terraform
        assert "ignore_changes = [settings[0].disk_size]" in terraform
        assert f"disk_size={storage_gb}" in python
        assert 'ignore_changes=["settings.diskSize"]' in python
        assert f"diskSize: {storage_gb}" in typescript
        assert 'ignoreChanges: ["settings.diskSize"]' in typescript
    else:
        assert "disk_size" not in terraform + python
        assert "diskSize" not in typescript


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
        components=[Component(id="web", label="Web", provider="azure", service="virtual_machines")],
    )
    assert 'location = "West Europe"' in render(spec)
    assert 'location="westeurope"' in render_pulumi_python(spec)
    assert 'location: "westeurope"' in render_pulumi_ts(spec)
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
    ("service", "config", "field", "location"),
    [
        ("compute_engine", {}, "zone", "europe-west1-b"),
        ("compute_engine", {"zone": "europe-west4-a"}, "zone", "europe-west4-a"),
        ("gke", {}, "location", "europe-west1"),
        ("gke", {"location": "europe-west4"}, "location", "europe-west4"),
        ("gke", {"location": "europe-west1-c"}, "location", "europe-west1-c"),
        ("cloud_run", {}, "location", "europe-west1"),
        ("cloud_run", {"location": "europe-west4"}, "location", "europe-west4"),
        ("cloud_storage", {}, "location", "europe-west1"),
        ("cloud_storage", {"location": "EU"}, "location", "EU"),
        ("bigquery", {}, "location", "europe-west1"),
        ("bigquery", {"location": "EU"}, "location", "EU"),
        ("cloud_sql", {}, "region", "europe-west2"),
    ],
)
def test_gcp_pulumi_and_terraform_share_effective_locations(service, config, field, location):
    spec = ArchSpec(
        name="GCP location comparison",
        provider="gcp",
        region="europe-west1",
        metadata={"gcp_use_design_region": True, **({"gcp_region": "europe-west2"} if service == "cloud_sql" else {})},
        components=[Component(id="workload", label="Workload", provider="gcp", service=service, config=config)],
    )
    assert f'{field}="{location}"' in render(spec).replace(" ", "")
    assert f'{field}="{location}"' in render_pulumi_python(spec)
    assert f'{field}: "{location}"' in render_pulumi_ts(spec)


@pytest.mark.parametrize("service", ["cloud_functions", "memorystore"])
def test_gcp_terraform_only_service_does_not_get_a_pulumi_location(service):
    spec = ArchSpec(
        name="Terraform-only location",
        provider="gcp",
        region="europe-west1",
        metadata={"gcp_use_design_region": True},
        components=[Component(id="workload", label="Workload", provider="gcp", service=service)],
    )
    hcl = render(spec)
    assert hcl.count('= "europe-west1"') == 2, "the provider and the resource"
    assert "us-central1" not in hcl
    assert "# Unsupported GCP service" in render_pulumi_python(spec).splitlines()
    assert "// Unsupported GCP service" in render_pulumi_ts(spec).splitlines()


@pytest.mark.parametrize(
    ("region", "zone", "location", "storage"),
    [
        ("us-central1", "us-central1-a", "us-central1", "US"),
        ("us-east1", "us-east1-b", "us-east1", "US"),
        ("asia-southeast1", "asia-southeast1-b", "asia-southeast1", "asia-southeast1"),
        # An AWS name is the default of a design, so it does not choose a place on Google Cloud.
        ("us-east-1", "us-central1-a", "us-central1", "US"),
        ("europe-west4-a", "europe-west4-b", "europe-west4", "europe-west4"),
    ],
)
def test_a_gcp_resource_follows_the_region_of_the_design(region, zone, location, storage):
    places = {
        "compute_engine": zone,
        "gke": location,
        "cloud_run": location,
        "cloud_functions": location,
        "memorystore": location,
        "cloud_storage": storage,
        "bigquery": storage,
    }
    for service, place in places.items():
        spec = ArchSpec(
            name="GCP places",
            provider="gcp",
            region=region,
            metadata={"gcp_use_design_region": True},
            components=[Component(id="workload", label="Workload", provider="gcp", service=service)],
        )
        assert gcp_resource_location(spec.components[0], spec) == place, service
        # The provider block can hold the same text, so read the resource alone.
        assert f'"{place}"' in render(spec).partition('resource "')[2], service


@pytest.mark.parametrize("metadata", [{}, {"gcp_use_design_region": False}, {"gcp_use_design_region": "true"}])
def test_a_saved_gcp_design_keeps_its_earlier_locations_without_an_opt_in(metadata):
    places = {
        "compute_engine": ("zone", "us-central1-a"),
        "gke": ("location", "us-central1"),
        "cloud_run": ("location", "us-central1"),
        "cloud_functions": ("location", "us-central1"),
        "memorystore": ("region", "us-central1"),
        "cloud_storage": ("location", "US"),
        "bigquery": ("location", "US"),
    }
    for service, (field, place) in places.items():
        spec = ArchSpec(
            name="Existing resources",
            provider="gcp",
            region="europe-west1",
            metadata={"gcp_region": "europe-west2", **metadata},
            components=[Component(id="workload", label="Workload", provider="gcp", service=service)],
        )
        assert f'{field}="{place}"' in render(spec).partition('resource "')[2].replace(" ", ""), service
        if service not in ("cloud_functions", "memorystore"):
            assert f'{field}="{place}"' in render_pulumi_python(spec), service
            assert f'{field}: "{place}"' in render_pulumi_ts(spec), service


def test_old_exports_keep_their_bucket_and_cloud_sql_location_behavior():
    spec = ArchSpec(
        name="Existing stateful resources",
        provider="gcp",
        region="europe-west1",
        components=[
            Component(id="bucket", label="Bucket", provider="gcp", service="cloud_storage", config={"location": "EU"}),
            Component(id="db", label="DB", provider="gcp", service="cloud_sql", config={"region": "europe-west2"}),
        ],
    )
    terraform = render(spec).replace(" ", "")
    assert 'location="US"' in terraform
    assert 'region="europe-west1"' in terraform
    assert 'region="europe-west2"' not in terraform

    python, typescript = render_pulumi_python(spec), render_pulumi_ts(spec)
    assert 'location="EU"' in python
    assert 'location: "EU"' in typescript
    assert "    region=" not in python
    assert "  region:" not in typescript

    spec.metadata["gcp_use_design_region"] = True
    assert 'region="europe-west2"' in render(spec).replace(" ", "")
    assert 'location="EU"' in render(spec).replace(" ", "")
    assert 'region="europe-west2"' in render_pulumi_python(spec)
    assert 'region: "europe-west2"' in render_pulumi_ts(spec)


@pytest.mark.parametrize(
    ("service", "key", "place"),
    [
        ("compute_engine", "region", "us-central1-a"),
        ("compute_engine", "zone", "us-central1-c"),
        ("gke", "region", "us-central1"),
        ("gke", "location", "us-central1"),
        ("cloud_run", "region", "us-central1"),
        ("cloud_functions", "region", "us-central1"),
        ("memorystore", "region", "us-central1"),
        ("cloud_storage", "region", "US"),
        ("cloud_storage", "location", "us-central1"),
        ("bigquery", "region", "US"),
        ("cloud_sql", "region", "us-central1"),
    ],
)
def test_a_component_keeps_its_own_place_in_each_export_and_in_the_price(service, key, place):
    # The region "us-central1" keeps each service where 1.10.1 put it.
    value = place if key in ("zone", "location") else "us-central1"
    part = Component(id="part", label="Part", provider="gcp", service=service, config={key: value})
    spec = ArchSpec(
        name="Own place",
        provider="gcp",
        region="europe-west4",
        metadata={"gcp_use_design_region": True},
        components=[part],
    )

    assert f'"{place}"' in render(spec).partition('resource "')[2]
    if service not in ("cloud_functions", "memorystore"):
        assert f'="{place}",' in render_pulumi_python(spec)
        assert f': "{place}",' in render_pulumi_ts(spec)
    detail = CostEngine().estimate(spec).pricing_confidence_detail
    assert "no catalog prices for europe-west4" not in detail


@pytest.mark.parametrize("empty", [None, ""])
def test_an_empty_gcp_region_does_not_replace_the_region_of_the_design(empty):
    spec = _cloud_sql_spec({}).model_copy(
        update={"region": "europe-west4", "metadata": {"gcp_region": empty, "gcp_use_design_region": True}}
    )
    spec.components.append(Component(id="vm", label="VM", service="compute_engine", provider="gcp"))
    assert 'region="europe-west4"' in render(spec).replace(" ", "")
    assert 'zone="europe-west4-b"' in render(spec).replace(" ", "")
    assert 'region="europe-west4",' in render_pulumi_python(spec)
    assert 'region: "europe-west4",' in render_pulumi_ts(spec)
    assert CostEngine().estimate(spec).region == "europe-west4"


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
        db.executemany(
            "INSERT INTO managed_services (id, provider_id, service, tier_name, price_per_hour) "
            "VALUES (?, 'gcp', 'cloud_sql', ?, ?)",
            [("db", "db-f1-micro", 1.0), ("db-custom", "db-custom-4-16384", 2.0)],
        )
    return catalog


def test_regional_quote_follows_provider_override_and_explicit_compute_zone(regional_catalog):
    spec = ArchSpec(
        name="Google region controls",
        provider="gcp",
        region="europe-west1",
        metadata={"gcp_region": "europe-west2", "gcp_use_design_region": True},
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
    moved = spec.model_copy(update={"metadata": {**spec.metadata, "gcp_region": "europe-west1"}})
    engine = CostEngine(catalog=regional_catalog)
    european_quote = engine.estimate(moved, require_known=True)
    override_quote = engine.estimate(spec, require_known=True)
    hcl = render(spec).replace(" ", "")
    assert 'region="europe-west2"' in hcl
    assert 'zone="us-central1-b"' in hcl
    assert 'region="europe-west2"' in render_pulumi_python(spec)
    assert 'region: "europe-west2"' in render_pulumi_ts(spec)
    assert 'zone="us-central1-b"' in render_pulumi_python(spec)
    assert 'zone: "us-central1-b"' in render_pulumi_ts(spec)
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


def _cloud_sql_spec(config):
    return ArchSpec(
        name="Cloud SQL design",
        provider="gcp",
        region="us-central1",
        components=[Component(id="db", label="DB", service="cloud_sql", provider="gcp", config=config)],
    )


def test_cloud_sql_exports_and_prices_a_nondefault_legacy_instance_class(regional_catalog):
    config = {"instance_class": "db-custom-4-16384", "availability_type": "REGIONAL", "storage_gb": 0}
    spec = _cloud_sql_spec(config)
    assert 'tier="db-custom-4-16384"' in render(spec).replace(" ", "")
    assert 'tier="db-custom-4-16384"' in render_pulumi_python(spec)
    assert 'tier: "db-custom-4-16384"' in render_pulumi_ts(spec)
    assert CostEngine(catalog=regional_catalog).estimate(spec, require_known=True).monthly_total == 2920.0


def test_cloud_sql_regional_cost_can_exceed_the_design_budget(regional_catalog, monkeypatch):
    engine = CostEngine(catalog=regional_catalog)
    monkeypatch.setattr("cloudwright.design_constraints.CostEngine", lambda: engine)
    options = DesignOptions(provider="gcp")
    config = {"tier": "db-f1-micro", "storage_gb": 0}
    zonal = _cloud_sql_spec({**config, "availability_type": "ZONAL"})
    zonal.constraints = Constraints(budget_monthly=1000)
    regional = _cloud_sql_spec({**config, "availability_type": "REGIONAL"})
    regional.constraints = zonal.constraints
    for spec, status, overrun in ((zonal, "met", 0.0), (regional, "violated", 460.0)):
        priced = assess_design(spec, options)
        budget = next(result for result in priced.metadata["requirements"] if result["name"] == "budget")
        assert budget["status"] == status
        assert budget["overrun"] == overrun


@pytest.mark.parametrize(
    ("settings", "monthly", "regional"),
    [
        ({}, 741.5, False),
        ({"multi_az": True}, 1483.0, True),
        ({"availability_type": "ZONAL", "multi_az": True}, 741.5, False),
        ({"availability_type": "REGIONAL", "multi_az": False}, 1483.0, True),
    ],
)
def test_cloud_sql_precedence_and_storage_cost(regional_catalog, settings, monthly, regional):
    config = {"tier": "db-f1-micro", "instance_class": "db-custom-4-16384", "storage_gb": 100}
    spec = _cloud_sql_spec({**config, **settings})
    assert CostEngine(catalog=regional_catalog).estimate(spec, require_known=True).monthly_total == monthly
    assert ('availability_type = "REGIONAL"' in render(spec)) is regional
    assert ('availability_type="REGIONAL"' in render_pulumi_python(spec)) is regional
    assert ('availabilityType: "REGIONAL"' in render_pulumi_ts(spec)) is regional


def test_cloud_sql_prices_regional_fallback_when_the_default_tier_is_absent(regional_catalog):
    with regional_catalog._connect() as connection:
        connection.execute(
            "DELETE FROM managed_services WHERE provider_id = 'gcp' AND service = 'cloud_sql' AND tier_name = ?",
            ("db-f1-micro",),
        )
        connection.commit()
    engine = CostEngine(catalog=regional_catalog)
    zonal = engine.estimate(_cloud_sql_spec({"availability_type": "ZONAL"}))
    regional_spec = _cloud_sql_spec({"availability_type": "REGIONAL"})
    regional = engine.estimate(regional_spec)
    assert regional.monthly_total == pytest.approx(2 * zonal.monthly_total)
    assert zonal.monthly_total > 0
    assert regional.breakdown[0].estimated
    assert regional.pricing_confidence == "low"
    assert regional.pricing_confidence_detail == "0/1 line items catalog-backed"

    assert 'tier="db-f1-micro"' in render(regional_spec).replace(" ", "")
    assert regional_catalog.get_service_pricing_with_match(
        "cloud_sql", "gcp", regional_spec.components[0].config, require_known_sku=True
    ) == (None, False)
    strict = engine.estimate(regional_spec, require_known=True)
    assert strict.unpriced_components == ["db"]
    assert strict.breakdown == []
    assert strict.pricing_confidence_detail.startswith("0/1 line items catalog-backed")


def test_cloud_sql_defaults_stay_zonal_and_use_the_default_tier(regional_catalog):
    config = {"storage_gb": 0}
    spec = _cloud_sql_spec(config)
    terraform = render(spec)
    python = render_pulumi_python(spec)
    typescript = render_pulumi_ts(spec)
    assert 'tier="db-f1-micro"' in terraform.replace(" ", "")
    assert 'tier="db-f1-micro"' in python
    assert 'tier: "db-f1-micro"' in typescript
    assert "availability_type" not in terraform and "availability_type" not in python
    assert "availabilityType" not in typescript
    assert CostEngine(catalog=regional_catalog).estimate(spec, require_known=True).monthly_total == 730.0


@pytest.mark.parametrize(
    ("availability", "engine", "recovery", "ts_recovery"),
    [
        ("REGIONAL", "POSTGRES_15", "point_in_time_recovery_enabled", "pointInTimeRecoveryEnabled"),
        ("regional", "MYSQL_8_0", "binary_log_enabled", "binaryLogEnabled"),
        ("REGIONAL", "SQLSERVER_2019_STANDARD", "point_in_time_recovery_enabled", "pointInTimeRecoveryEnabled"),
        (" ZONAL ", "POSTGRES_15", None, None),
    ],
)
def test_cloud_sql_export_carries_explicit_availability(availability, engine, recovery, ts_recovery):
    config = {"tier": "db-custom-2-7680", "database_version": engine, "availability_type": availability}
    spec = _cloud_sql_spec(config)
    terraform = render(spec)
    python = render_pulumi_python(spec)
    typescript = render_pulumi_ts(spec)
    normalized = availability.strip().upper()
    assert f'availability_type = "{normalized}"' in terraform
    assert f'availability_type="{normalized}"' in python
    assert f'availabilityType: "{normalized}"' in typescript
    if recovery:
        assert "backup_configuration {" in terraform and "enabled = true" in terraform
        assert f"{recovery} = true" in terraform
        assert "backup_configuration=gcp.sql.DatabaseInstanceSettingsBackupConfigurationArgs(" in python
        assert "enabled=True" in python
        assert f"{recovery}=True" in python
        assert "backupConfiguration: {" in typescript and "enabled: true" in typescript
        assert f"{ts_recovery}: true" in typescript
    else:
        assert "backup_configuration" not in terraform and "backup_configuration" not in python
        assert "backupConfiguration" not in typescript


def _cloud_sql_spec_with_an_aws_region():
    return _cloud_sql_spec({}).model_copy(update={"region": "us-east-1"})


def test_terraform_does_not_give_google_an_aws_region():
    terraform = render(_cloud_sql_spec_with_an_aws_region()).replace(" ", "")
    # Without a region here, GOOGLE_REGION applies.
    assert 'provider"google"{\n}' in terraform
    assert "us-east-1" not in terraform


def test_pulumi_python_does_not_give_google_an_aws_region():
    python = render_pulumi_python(_cloud_sql_spec_with_an_aws_region())
    assert 'gcp_region = "us-central1"' in python
    assert "    region=" not in python
    assert "us-east-1" not in python


def test_pulumi_typescript_does_not_give_google_an_aws_region():
    typescript = render_pulumi_ts(_cloud_sql_spec_with_an_aws_region())
    assert 'const gcpRegion = "us-central1";' in typescript
    assert "  region:" not in typescript
    assert "us-east-1" not in typescript


def test_quote_uses_the_exported_region_for_a_design_with_an_aws_region(regional_catalog):
    quote = CostEngine(catalog=regional_catalog).estimate(_cloud_sql_spec_with_an_aws_region(), require_known=True)
    assert quote.region == "us-central1"


@pytest.mark.parametrize("region", ["europe-west2", "us-east1", "northamerica-northeast1"])
def test_exports_keep_a_gcp_region_that_has_no_catalog_prices(region):
    spec = _cloud_sql_spec({}).model_copy(update={"region": region})
    assert f'region="{region}"' in render(spec).replace(" ", "")
    assert f'gcp_region = "{region}"' in render_pulumi_python(spec)
    assert f'const gcpRegion = "{region}";' in render_pulumi_ts(spec)


@pytest.mark.parametrize("region", ["europe-west2", "us-east1", "northamerica-northeast1"])
@pytest.mark.parametrize(
    ("service", "config"),
    [
        ("cloud_sql", {}),
        ("cloud_storage", {"location": "REGION"}),
        ("compute_engine", {"zone": "REGION-a", "machine_type": "e2-medium"}),
    ],
)
def test_quote_for_a_region_without_catalog_prices_is_not_exact(region, service, config):
    config = {key: value.replace("REGION", region) for key, value in config.items()}
    part = Component(id="part", label="Part", service=service, provider="gcp", config=config)
    spec = ArchSpec(
        name="Unlisted region",
        provider="gcp",
        region=region,
        metadata={"gcp_use_design_region": True},
        components=[part],
    )

    quote = CostEngine().estimate(spec, require_known=True)

    assert quote.region == region
    assert (quote.breakdown[0].confidence, quote.breakdown[0].estimated) == ("low", True)
    assert quote.pricing_confidence == "low"
    assert f"no catalog prices for {region}" in quote.pricing_confidence_detail


def test_quote_with_a_regional_catalog_price_stays_exact(regional_catalog):
    part = Component(id="vm", label="VM", service="compute_engine", provider="gcp", config={"zone": "europe-west2-a"})
    spec = ArchSpec(name="Regional row", provider="gcp", region="europe-west2", components=[part])

    quote = CostEngine(catalog=regional_catalog).estimate(spec, require_known=True)

    assert quote.breakdown[0].confidence == "high"
    assert "no catalog prices" not in quote.pricing_confidence_detail


@pytest.mark.parametrize("region", ["us-east-1", "eastus", "", "us-central1-a"])
def test_a_name_without_the_gcp_region_form_is_not_a_gcp_region(region):
    spec = _cloud_sql_spec({}).model_copy(update={"region": region})
    assert 'gcp_region = "us-central1"' in render_pulumi_python(spec)


@pytest.mark.parametrize(
    ("service", "config", "field", "exported_location", "approved"),
    [
        ("memorystore", {}, "region", "europe-west1", True),
        ("memorystore", {"region": "us-central1"}, "region", "us-central1", False),
        ("cloud_functions", {}, "location", "europe-west1", True),
        ("cloud_functions", {"location": "us-central1"}, "location", "us-central1", False),
        ("cloud_run", {"location": "us-central1"}, "location", "us-central1", False),
        ("gke", {"location": "europe-west1-b"}, "location", "europe-west1-b", True),
        ("bigquery", {}, "location", "europe-west1", True),
        ("bigquery", {"location": "US"}, "location", "US", False),
        ("cloud_storage", {}, "location", "europe-west1", True),
        ("cloud_storage", {"location": "US"}, "location", "US", False),
        ("cloud_storage", {"location": "europe-west1"}, "location", "europe-west1", True),
    ],
)
def test_design_and_residency_account_for_exported_location(service, config, field, exported_location, approved):
    component = Component(id="resource", label="Resource", service=service, provider="gcp", config=config)
    spec = ArchSpec(
        name="GCP regional design",
        provider="gcp",
        region="europe-west1",
        metadata={"gcp_use_design_region": True},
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


def test_cloud_sql_change_review_prices_regional_high_availability(regional_catalog):
    config = {"tier": "db-f1-micro", "storage_gb": 0}
    zonal = _cloud_sql_spec({**config, "availability_type": "ZONAL"})
    regional = _cloud_sql_spec({**config, "availability_type": "REGIONAL"})
    costs = review_change(zonal, regional, engine=CostEngine(catalog=regional_catalog)).cost
    assert costs.base.monthly_total == 730.0
    assert costs.head.monthly_total == 1460.0
    assert costs.delta_monthly == 730.0
