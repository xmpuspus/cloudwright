"""Cost-credibility tests (July 2026 audit).

Covers four defects verified in the audit:
1. CostEstimate.as_of stamped today's date on stale (Feb 2026) catalog pricing.
2. Cross-provider Alternative dropped the confidence signal entirely.
3. Region-aware pricing ignored real per-region catalog rows in favor of a
   static multiplier, even where the catalog has genuine regional data.
4. Aggregate pricing_confidence was binary (high/low) with no ratio detail.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from shutil import copyfile

import pytest
from cloudwright.catalog import Catalog
from cloudwright.catalog.store import _BUNDLED_DB
from cloudwright.cost import CostEngine
from cloudwright.spec import ArchSpec, Component


def _ec2_spec(region: str = "us-east-1", instance_type: str = "t3.medium") -> ArchSpec:
    return ArchSpec(
        name="EC2 Only",
        provider="aws",
        region=region,
        components=[
            Component(
                id="web",
                service="ec2",
                provider="aws",
                label="Web",
                tier=2,
                config={"instance_type": instance_type},
            ),
        ],
        connections=[],
    )


def _rds_spec(region: str = "us-east-1") -> ArchSpec:
    return ArchSpec(
        name="RDS Only",
        provider="aws",
        region=region,
        components=[
            Component(
                id="db",
                service="rds",
                provider="aws",
                label="DB",
                tier=3,
                config={"instance_class": "db.t3.medium", "storage_gb": 50},
            ),
        ],
        connections=[],
    )


def _mixed_spec() -> ArchSpec:
    """One catalog-backed component, one formula/fallback component."""
    return ArchSpec(
        name="Mixed",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="web",
                service="ec2",
                provider="aws",
                label="Web",
                tier=2,
                config={"instance_type": "t3.medium"},
            ),
            Component(
                id="mystery",
                service="definitely_unknown_service_xyz",
                provider="aws",
                label="?",
                tier=2,
                config={},
            ),
        ],
        connections=[],
    )


class TestPricesAsOfReflectsCatalogRefresh:
    def test_as_of_matches_catalog_refresh_not_today(self):
        engine = CostEngine()
        refresh_date = engine.catalog.get_catalog_refresh_date()
        assert refresh_date, "bundled catalog.db must carry catalog_metadata rows"

        est = engine.estimate(_ec2_spec())
        assert est.as_of == refresh_date
        # The bundled catalog was refreshed in Feb 2026; today (test run date) is later.
        assert est.as_of != date.today().isoformat()

    def test_prices_as_of_field_present_and_matches_as_of(self):
        engine = CostEngine()
        est = engine.estimate(_ec2_spec())
        assert est.prices_as_of == est.as_of

    def test_estimated_on_is_todays_date(self):
        engine = CostEngine()
        est = engine.estimate(_ec2_spec())
        assert est.estimated_on == date.today().isoformat()

    def test_catalog_refresh_date_none_when_metadata_empty(self, tmp_path):
        """A fresh catalog with no refresh history reports no fabricated freshness."""
        empty_db = tmp_path / "empty_catalog.db"
        catalog = Catalog(db_path=empty_db)
        assert catalog.get_catalog_refresh_date() is None

    def test_as_of_falls_back_to_today_when_catalog_has_no_metadata(self, tmp_path):
        """Without any catalog_metadata, as_of should still be populated (fallback to today)
        rather than left blank — it just can't claim a real refresh date it doesn't have.
        """
        empty_db = tmp_path / "empty_catalog2.db"
        catalog = Catalog(db_path=empty_db)
        engine = CostEngine(catalog=catalog)
        est = engine.estimate(_ec2_spec())
        assert est.as_of == date.today().isoformat()
        assert est.prices_as_of is None


class TestAlternativeCarriesConfidence:
    def test_an_estimate_records_both_pricing_selectors(self):
        estimate = CostEngine().estimate(_ec2_spec(), pricing_tier="reserved_1yr", workload_profile="large")
        assert estimate.pricing_tier == "reserved_1yr"
        assert estimate.workload_profile == "large"

    def test_strict_comparison_leaves_an_unmapped_service_unpriced(self):
        source = ArchSpec(
            name="DNS service",
            components=[Component(id="dns", service="route53", provider="aws", label="DNS")],
        )
        engine = CostEngine()
        [alternative] = engine.compare_providers(source, ["databricks"], require_known=True)
        assert alternative.spec.cost_estimate.unpriced_components == ["dns"]
        assert alternative.monthly_total is None and alternative.priced_subtotal == 0

    def test_partial_alternative_keeps_the_subtotal_and_drops_the_old_quote(self):
        from cloudwright.spec import CostEstimate

        engine = CostEngine()
        spec = _ec2_spec().model_copy(update={"cost_estimate": CostEstimate(monthly_total=1000)})
        spec.components.append(Component(id="unknown", service="unpriced", provider="aws", label="Unpriced"))
        [alternative] = engine.compare_providers(spec, ["gcp", "gcp"], require_known=True)
        assert alternative.monthly_total is None and not alternative.total_complete
        assert alternative.priced_subtotal == alternative.spec.cost_estimate.monthly_total > 0
        assert alternative.spec.cost_estimate.unpriced_components == ["unknown"]
        assert spec.cost_estimate.monthly_total == 1000

    def test_compare_providers_alternative_has_confidence(self):
        engine = CostEngine()
        spec = _ec2_spec()
        alts = engine.compare_providers(spec, ["gcp"])
        assert len(alts) == 1
        alt = alts[0]
        assert alt.pricing_confidence in ("high", "medium", "low")
        assert "/" in alt.pricing_confidence_detail

    def test_alternative_model_has_confidence_fields_with_defaults(self):
        from cloudwright.spec import Alternative

        alt = Alternative(provider="gcp", monthly_total=100.0)
        assert hasattr(alt, "pricing_confidence")
        assert hasattr(alt, "pricing_confidence_detail")

    def test_alternative_confidence_matches_its_own_estimate(self):
        """The Alternative's confidence should reflect the alt spec's own cost
        estimate, not just copy the origin spec's confidence.
        """
        engine = CostEngine()
        spec = _mixed_spec()
        alts = engine.compare_providers(spec, ["gcp"])
        alt = alts[0]
        alt_estimate = engine.estimate(alt.spec)
        assert alt.pricing_confidence == alt_estimate.pricing_confidence
        assert alt.pricing_confidence_detail == alt_estimate.pricing_confidence_detail


class TestRegionAwarePricing:
    def test_real_regional_row_used_when_available(self):
        """t3.medium has a genuine aws:eu-west-1 pricing row in the catalog —
        the estimate should use it directly rather than the static multiplier.
        """
        catalog = Catalog()
        real_hourly = catalog.get_instance_price_for_region("t3.medium", "aws", "eu-west-1")
        assert real_hourly is not None, "expected a real eu-west-1 catalog row for t3.medium"

        engine = CostEngine(catalog=catalog)
        est = engine.estimate(_ec2_spec(region="eu-west-1"))
        item = est.breakdown[0]

        expected_monthly = round(real_hourly * 730, 2)
        assert item.monthly == pytest.approx(expected_monthly)
        assert item.confidence == "high"

        # Sanity: the real regional price must differ from a naive baseline*multiplier
        # guess, proving the test actually exercises the regional-row path.
        baseline_hourly = catalog.get_instance_price_for_region("t3.medium", "aws", "us-east-1")
        naive_guess = round(baseline_hourly * 730 * 1.08, 2)
        assert expected_monthly != naive_guess

    def test_multiplier_downgrades_confidence_when_no_regional_row(self):
        """RDS pricing has no per-region rows in the catalog schema at all, so any
        non-baseline region must fall back to the static multiplier — and that
        fallback must not be reported as high confidence.
        """
        engine = CostEngine()
        est = engine.estimate(_rds_spec(region="eu-west-1"))
        item = est.breakdown[0]
        assert item.confidence == "medium"
        assert item.estimated is False  # still catalog-derived, just region-rescaled
        # A medium-confidence, region-rescaled line item is not a formula/fallback
        # guess, so it must not flip the legacy binary aggregate to "low".
        assert est.pricing_confidence == "high"

    def test_baseline_region_stays_high_confidence(self):
        engine = CostEngine()
        est = engine.estimate(_rds_spec(region="us-east-1"))
        item = est.breakdown[0]
        assert item.confidence == "high"

    def test_compute_instance_without_regional_row_falls_back_to_multiplier(self):
        """A region with no seeded pricing rows at all (e.g. sa-east-1) must fall
        back to the baseline * multiplier estimate and be marked medium confidence.
        """
        catalog = Catalog()
        assert catalog.get_instance_price_for_region("t3.medium", "aws", "sa-east-1") is None

        engine = CostEngine(catalog=catalog)
        est = engine.estimate(_ec2_spec(region="sa-east-1"))
        item = est.breakdown[0]
        assert item.confidence == "medium"


class TestPricingConfidenceDetailRatio:
    def test_ratio_detail_present_for_mixed_spec(self):
        engine = CostEngine()
        est = engine.estimate(_mixed_spec())
        assert est.pricing_confidence_detail == "1/2 line items catalog-backed"

    def test_ratio_detail_all_catalog_backed(self):
        engine = CostEngine()
        est = engine.estimate(_ec2_spec())
        assert est.pricing_confidence_detail == "1/1 line items catalog-backed"

    def test_ratio_detail_none_catalog_backed(self):
        engine = CostEngine()
        spec = ArchSpec(
            name="All Unknown",
            provider="aws",
            region="us-east-1",
            components=[
                Component(
                    id="mystery",
                    service="definitely_unknown_service_xyz",
                    provider="aws",
                    label="?",
                    tier=2,
                    config={},
                ),
            ],
            connections=[],
        )
        est = engine.estimate(spec)
        assert est.pricing_confidence_detail == "0/1 line items catalog-backed"

    def test_legacy_pricing_confidence_field_still_binary(self):
        """Back-compat: the old aggregate field stays high/low even though
        per-line confidence now has a medium tier.
        """
        engine = CostEngine()
        est = engine.estimate(_mixed_spec())
        assert est.pricing_confidence in ("high", "low")
        assert est.pricing_confidence == "low"

        est_clean = engine.estimate(_ec2_spec(region="eu-west-1"))
        # eu-west-1 with a real catalog row is still fully catalog-backed —
        # a medium-confidence *region* estimate is not a formula/fallback estimate,
        # so the legacy aggregate should remain "high".
        assert est_clean.pricing_confidence == "high"


@pytest.mark.parametrize(
    ("service", "config"),
    [
        ("rds", {"instance_class": "db.fixture.missing"}),
        ("elasticache", {"node_type": "cache.fixture.missing"}),
    ],
)
def test_only_permissive_pricing_uses_defaults_for_an_unknown_named_sku(tmp_path, service, config):
    engine = CostEngine(catalog=Catalog(tmp_path / "empty.db"))
    spec = _rds_spec()
    component = spec.components[0]
    component.service = service
    component.config = config

    strict = engine.estimate(spec, require_known=True)
    assert strict.unpriced_components == [component.id]
    assert strict.breakdown == []
    assert engine.estimate(spec).monthly_total > 0


def test_strict_pricing_can_quote_an_explicit_zero_usage_formula(tmp_path):
    engine = CostEngine(catalog=Catalog(tmp_path / "empty.db"))
    spec = _ec2_spec()
    spec.components[0].service = "kinesis"
    spec.components[0].config = {"shards": 0.0}

    estimate = engine.estimate(spec, require_known=True)
    assert estimate.unpriced_components == []
    assert [item.monthly for item in estimate.breakdown] == [0.0]
    assert estimate.monthly_total == 0.0


def test_provider_comparison_uses_requested_tier_and_workload():
    engine = CostEngine()
    [alternative] = engine.compare_providers(
        _ec2_spec(), ["gcp"], "large", pricing_tier="reserved_1yr", require_known=True
    )
    priced = engine.estimate(alternative.spec, "reserved_1yr", "large", require_known=True)
    default = engine.estimate(alternative.spec)
    assert alternative.provider == "gcp"
    assert priced.unpriced_components == []
    assert alternative.monthly_total == priced.monthly_total
    assert alternative.monthly_total != default.monthly_total


def test_default_comparison_keeps_numeric_subtotals_and_strict_reports_unknown():
    from cloudwright.spec import Connection

    spec = _ec2_spec()
    spec.components.append(spec.components[0].model_copy(update={"id": "api", "label": "API"}))
    spec.connections = [Connection(source="web", target="api")]
    engine = CostEngine()
    [legacy] = engine.compare_providers(spec, ["gcp"])
    [strict] = engine.compare_providers(spec, ["gcp"], require_known=True)
    assert isinstance(legacy.monthly_total, float)
    assert legacy.monthly_total == legacy.priced_subtotal == strict.priced_subtotal > 0
    assert not legacy.total_complete and not strict.total_complete
    assert strict.monthly_total is None
    assert strict.spec.cost_estimate.omitted_transfer_connections == [0]


@pytest.mark.parametrize(
    ("source_region", "target", "target_region", "rendered_location"),
    [
        ("us-east-1", "gcp", "us-central1", 'zone="us-central1-a"'),
        ("us-west-2", "gcp", "us-west1", 'zone="us-west1-a"'),
        ("eu-west-1", "gcp", "europe-west1", 'zone="europe-west1-b"'),
        ("ap-southeast-1", "gcp", "asia-southeast1", 'zone="asia-southeast1-a"'),
        ("eu-west-1", "azure", "westeurope", 'location="WestEurope"'),
    ],
)
def test_comparison_quotes_the_catalog_equivalent_region_used_by_terraform(
    source_region, target, target_region, rendered_location
):
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec(source_region)
    spec.metadata["gcp_region"] = "us-east-1"
    spec.components[0].config.update(zone=f"{source_region}a", region=source_region, location=source_region)
    engine = CostEngine()
    [alternative] = engine.compare_providers(spec, [target], require_known=True)
    projected = alternative.spec
    assert alternative.total_complete
    assert projected.region == projected.cost_estimate.region == target_region
    hcl = render(projected).replace(" ", "")
    assert source_region not in hcl and "us-east-1" not in hcl
    assert rendered_location in hcl
    if target == "gcp":
        assert f'region="{target_region}"' in hcl
    assert spec.region == source_region and spec.components[0].config["zone"] == f"{source_region}a"
    assert spec.metadata["gcp_region"] == "us-east-1"


def test_comparison_keeps_a_valid_target_override_and_placement_already_on_target():
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec()
    spec.metadata["gcp_region"] = "europe-west1"
    other = Component(
        id="existing",
        label="Existing GCP workload",
        provider="gcp",
        service="compute_engine",
        config={"machine_type": "e2-medium", "zone": "us-west1-a"},
    )
    spec.components.append(other)
    [alternative] = CostEngine().compare_providers(spec, ["gcp"])
    projected = alternative.spec
    assert projected.region == projected.cost_estimate.region == "europe-west1"
    assert projected.components[1].config == other.config
    hcl = render(projected).replace(" ", "")
    assert 'region="europe-west1"' in hcl
    assert 'zone="europe-west1-b"' in hcl
    assert 'zone="us-west1-a"' in hcl


def test_comparison_falls_back_to_a_supported_target_region():
    spec = _ec2_spec("us-gov-west-1")
    [alternative] = CostEngine().compare_providers(spec, ["gcp"])
    assert alternative.spec.region == "us-west1"
    assert alternative.spec.components[0].config["zone"] == "us-west1-a"


def test_gcp_comparison_places_mapped_storage_in_the_target_region():
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    source = ArchSpec(
        name="European storage",
        provider="aws",
        region="eu-west-1",
        components=[
            Component(id="mapped", provider="aws", service="s3", label="Mapped", config={"location": "eu-west-1"}),
            Component(
                id="existing", provider="gcp", service="cloud_storage", label="Existing", config={"location": "EU"}
            ),
        ],
    )
    [alternative] = CostEngine().compare_providers(source, ["gcp"], require_known=True)
    assert alternative.spec.region == "europe-west1"
    assert alternative.total_complete
    assert [component.config["location"] for component in alternative.spec.components] == ["europe-west1", "EU"]
    terraform = render(alternative.spec).replace(" ", "")
    assert 'location="europe-west1"' in terraform
    assert 'location="US"' in terraform
    assert 'location="EU"' not in terraform
    assert 'location="europe-west1"' in render_pulumi_python(alternative.spec)
    assert 'location: "europe-west1"' in render_pulumi_ts(alternative.spec)
    assert source.components[0].config["location"] == "eu-west-1"


@pytest.fixture
def bundled_engine(tmp_path):
    db_path = tmp_path / "catalog.db"
    copyfile(_BUNDLED_DB, db_path)
    return CostEngine(Catalog(db_path))


def test_gcp_provider_override_does_not_change_mixed_aws_instance_pricing(bundled_engine):
    from cloudwright.exporter.terraform import render

    source = _ec2_spec(instance_type="m5.large")
    source.provider = "gcp"
    source.components.append(
        Component(id="sql", provider="gcp", service="cloud_sql", label="Database", config={"tier": "db-n1-standard-2"})
    )
    source.metadata["gcp_region"] = "us-central1"
    baseline = bundled_engine.estimate(source, require_known=True)
    source.metadata["gcp_region"] = "europe-west1"
    european = bundled_engine.estimate(source, require_known=True)

    assert baseline.breakdown[0].monthly == pytest.approx(70.08)
    assert european.breakdown[0] == baseline.breakdown[0]
    assert european.breakdown[1].monthly != baseline.breakdown[1].monthly
    assert 'provider "aws" {\n  region = "us-east-1"' in render(source)
    assert 'region  = "europe-west1"' in render(source)


@pytest.mark.parametrize("require_known", [False, True])
def test_zero_vm_replicas_have_no_compute_charge_for_an_unlisted_sku(bundled_engine, require_known):
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec(instance_type="m5.unlisted")
    spec.components[0].config.update(count=0, storage_gb=50)
    estimate = bundled_engine.estimate(spec, require_known=require_known)
    assert estimate.monthly_total == 0
    assert estimate.unpriced_components == []
    assert (estimate.breakdown[0].monthly, estimate.breakdown[0].estimated) == (0, False)
    assert "count=0" in render(spec).replace(" ", "")


@pytest.mark.parametrize("provider", ["gcp", "azure"])
def test_zero_vm_replica_comparison_does_not_need_a_sku_equivalent(bundled_engine, provider):
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec(instance_type="m5.unlisted")
    spec.components[0].config["count"] = 0
    [alternative] = bundled_engine.compare_providers(spec, [provider], require_known=True)
    assert alternative.total_complete
    assert alternative.monthly_total == 0
    assert alternative.spec.cost_estimate.unpriced_components == []
    config = alternative.spec.components[0].config
    assert config["count"] == 0
    assert "m5.unlisted" not in config.values()
    assert "count=0" in render(alternative.spec).replace(" ", "")


@pytest.mark.parametrize(
    ("provider", "service", "price"),
    [
        ("gcp", "api_gateway", 15.0),
        ("azure", "app_service", 55.0),
        ("databricks", "databricks_dashboard", 0.0),
        ("aws", "iam", 0.0),
        ("aws", "cloudwatch", 5.0),
        ("azure", "users", 0.0),
    ],
)
def test_native_provider_aliases_and_actors_keep_their_strict_quotes(bundled_engine, provider, service, price):
    spec = ArchSpec(
        name="Native service",
        provider=provider,
        region="us-east-1",
        components=[Component(id="native", label="Native", service=service, provider=provider)],
    )
    estimate = bundled_engine.estimate(spec, require_known=True)
    assert estimate.unpriced_components == []
    assert estimate.monthly_total == pytest.approx(price)


def test_profile_repricing_keeps_explicit_edits_and_parallel_edge_values(bundled_engine):
    from cloudwright.spec import Connection

    source = _ec2_spec(instance_type="m5.large")
    source.components.append(source.components[0].model_copy(update={"id": "api", "config": {"count": 0}}))
    source.connections = [
        Connection(source="web", target="api", protocol="https"),
        Connection(source="web", target="api", protocol="grpc"),
        Connection(source="web", target="api", protocol="tcp", estimated_monthly_gb=200),
    ]
    saved = bundled_engine.price(source, workload_profile="medium", require_known=True)
    [resized] = bundled_engine.compare_providers(saved, ["gcp"], "large", require_known=True)
    assert [component.config["count"] for component in resized.spec.components] == [6, 0]
    assert [connection.estimated_monthly_gb for connection in resized.spec.connections] == [1000, 1000, 200]
    saved.components[0].config["count"] = 5
    saved.connections[0].estimated_monthly_gb = 0
    saved.connections.reverse()

    refreshed = bundled_engine.price(saved, workload_profile="large", require_known=True)
    assert [component.config["count"] for component in refreshed.components] == [5, 0]
    assert [connection.estimated_monthly_gb for connection in refreshed.connections] == [200, 1000, 0]
    assert refreshed.cost_estimate.defaulted_transfer_connections == [1]
    [alternative] = bundled_engine.compare_providers(saved, ["gcp"], "large", require_known=True)
    assert [component.config["count"] for component in alternative.spec.components] == [5, 0]
    assert [connection.estimated_monthly_gb for connection in alternative.spec.connections] == [200, 1000, 0]


def test_strict_estimate_rejects_a_negative_non_vm_quantity(bundled_engine):
    spec = ArchSpec(
        name="Negative storage",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="database", provider="aws", service="rds", label="DB", config={"storage_gb": -1}),
        ],
    )
    with pytest.raises(ValueError, match="Pricing quantities must be finite and non-negative"):
        bundled_engine.estimate(spec, require_known=True)


@pytest.mark.parametrize("size", [None, "", "  "])
@pytest.mark.parametrize(
    ("provider", "service", "key"),
    [
        ("aws", "ec2", "instance_type"),
        ("gcp", "compute_engine", "machine_type"),
        ("azure", "virtual_machines", "size"),
    ],
)
def test_an_empty_vm_size_is_the_default_size_in_the_price_and_the_export(bundled_engine, provider, service, key, size):
    from cloudwright.exporter.terraform import render

    def spec(config):
        part = Component(id="vm", provider=provider, service=service, label="VM", config=config)
        return ArchSpec(name="Default VM", provider=provider, region="us-east-1", components=[part])

    quote = bundled_engine.estimate(spec({key: size}), require_known=True)
    assert quote.breakdown == bundled_engine.estimate(spec({}), require_known=True).breakdown
    assert quote.monthly_total > 0
    assert render(spec({key: size})) == render(spec({}))
    target = "aws" if provider != "aws" else "gcp"
    [alternative] = bundled_engine.compare_providers(spec({key: size}), [target], require_known=True)
    assert alternative.total_complete


@pytest.mark.parametrize(
    ("provider", "key"),
    [
        ("gcp", "machine_type"),
        ("gcp", "instance_type"),
        ("gcp", "vm_size"),
        ("GCP", "vm_size"),
    ],
)
def test_gcp_compute_engine_prices_and_exports_legacy_vm_selectors(bundled_engine, provider, key):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render
    from cloudwright.parsing import _parse_arch_spec

    spec = ArchSpec(
        name="GCP VM",
        provider=provider,
        region="us-central1",
        components=[
            Component(
                id="vm",
                provider=provider,
                service="compute_engine",
                label="VM",
                config={key: "n2-standard-8", "count": 1},
            ),
        ],
    )
    quote = bundled_engine.estimate(spec, require_known=True)
    parsed = _parse_arch_spec(spec.model_dump(), None)
    assert bundled_engine.estimate(parsed, require_known=True).monthly_total == quote.monthly_total
    assert quote.monthly_total == pytest.approx(283.53)
    assert not quote.unpriced_components
    assert quote.breakdown[0].notes.startswith("n2-standard-8")
    assert 'machine_type="n2-standard-8"' in render(spec).replace(" ", "")
    assert 'machine_type="n2-standard-8"' in render_pulumi_python(spec)
    assert 'machineType: "n2-standard-8"' in render_pulumi_ts(spec)


def test_provider_comparison_materializes_profile_sizing_in_the_exportable_design(bundled_engine):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render
    from cloudwright.spec import Connection

    spec = _ec2_spec(instance_type="m5.large")
    spec.components.append(
        spec.components[0].model_copy(update={"id": "worker", "label": "Worker", "config": {"count": 0}})
    )
    spec.connections = [
        Connection(source="web", target="worker"),
        Connection(source="worker", target="web", estimated_monthly_gb=0),
    ]
    original = spec.model_dump()

    [alternative] = bundled_engine.compare_providers(spec, ["gcp"], "large", require_known=True)
    projected = alternative.spec
    assert spec.model_dump() == original
    assert [component.config["count"] for component in projected.components] == [6, 0]
    assert [connection.estimated_monthly_gb for connection in projected.connections] == [1000, 0]
    assert projected.cost_estimate.defaulted_transfer_connections == [0]
    assert projected.cost_estimate.workload_profile == "large"
    assert alternative.total_complete
    assert alternative.monthly_total == pytest.approx(545.30)
    assert "count        = 6" in render(projected)
    assert "while web_replica < 6:" in render_pulumi_python(projected)
    assert "web_replica < 6;" in render_pulumi_ts(projected)

    reloaded = ArchSpec.model_validate_json(projected.model_dump_json())
    again = bundled_engine.estimate(reloaded, require_known=True)
    assert again.monthly_total == alternative.monthly_total
    # The design keeps the volume that the profile chose, and the estimate still says that nobody measured it.
    assert again.defaulted_transfer_connections == [0]
    assert [line.notes for line in again.breakdown] == ["n2-standard-2, 6x", "e2-medium, 0 replicas"]


@pytest.mark.parametrize(
    ("config", "profile", "in_each_zone", "nodes"),
    [
        # A cluster in a region has three zones, and Google starts initial_node_count nodes in each one.
        ({}, None, 1, 3),
        ({}, "large", 5, 15),
        ({"initial_node_count": 4, "node_count": 8}, "large", 4, 12),
        ({"node_count": 3}, "large", 1, 3),
        ({"num_nodes": 4}, "large", 2, 6),
        ({"node_count": "3", "count": 5}, None, 1, 3),
        ({"node_count": None}, "large", 5, 15),
        ({"node_count": 4, "location": "us-central1-a"}, None, 4, 4),
        ({"node_count": 0}, None, 0, 0),
        # The export already has three zones, so this flag adds nothing.
        ({"node_count": 3, "multi_az": True}, None, 1, 3),
    ],
)
def test_gke_quote_and_export_use_the_same_node_count(bundled_engine, config, profile, in_each_zone, nodes):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    spec = ArchSpec(
        name="GKE",
        provider="gcp",
        region="us-central1",
        components=[Component(id="cluster", label="Cluster", service="gke", provider="gcp", config=config)],
    )
    priced = bundled_engine.price(spec, workload_profile=profile, require_known=True)
    restored = ArchSpec.model_validate_json(priced.model_dump_json())
    assert restored.cost_estimate.unpriced_components == []
    assert restored.cost_estimate.monthly_total == pytest.approx(200 * nodes)
    assert bundled_engine.estimate(restored, require_known=True).monthly_total == pytest.approx(200 * nodes)
    assert restored.cost_estimate.breakdown[0].notes == f"{nodes} nodes"
    exports = [render(restored), render_pulumi_python(restored), render_pulumi_ts(restored)]
    assert f"initial_node_count={in_each_zone}\n" in exports[0].replace(" ", "")
    assert f"initial_node_count={in_each_zone}," in exports[1]
    assert f"initialNodeCount: {in_each_zone}," in exports[2]
    assert all(("in each of three zones" in text) is (nodes != in_each_zone) for text in exports)


@pytest.mark.parametrize(
    ("provider", "service", "written", "read"),
    [
        ("aws", "ec2", {"instance_type": "m5.large", "count": "3"}, {"instance_type": "m5.large", "count": 3}),
        ("aws", "ec2", {"instance_type": "m5.large", "count": None}, {"instance_type": "m5.large"}),
        ("gcp", "cloud_sql", {"tier": "db-f1-micro", "storage_gb": "100"}, {"tier": "db-f1-micro", "storage_gb": 100}),
        ("gcp", "cloud_sql", {"tier": "db-f1-micro", "storage_gb": None}, {"tier": "db-f1-micro"}),
        # Google does not make a smaller disk.
        ("gcp", "cloud_sql", {"tier": "db-f1-micro", "storage_gb": 5}, {"tier": "db-f1-micro", "storage_gb": 10}),
        ("gcp", "cloud_storage", {"storage_gb": "2.5"}, {"storage_gb": 2.5}),
        ("aws", "waf", {"rules": ["common", "sql"]}, {"rules": 2}),
        ("aws", "waf", {"rules": "https-redirect"}, {"rules": 1}),
        ("aws", "s3", {"storage_gb": 100, "rules": ["expire-90d"]}, {"storage_gb": 100}),
        ("aws", "rds", {"instance_class": "db.t3.medium", "storage_gb": 5}, {"instance_class": "db.t3.medium"}),
        ("aws", "rds", {}, {"instance_class": "db.t3.medium"}),
        (
            "aws",
            "rds",
            {"instance_class": "db.t3.medium", "allocated_storage": "300", "storage_gb": 50},
            {"instance_class": "db.t3.medium", "storage_gb": 300},
        ),
        ("aws", "ecs", {"count": 4}, {"desired_count": 4}),
        ("aws", "ecs", {"count": 9, "desired_count": 4}, {"desired_count": 4}),
    ],
)
def test_a_quoted_or_missing_quantity_gives_the_same_price_and_export(bundled_engine, provider, service, written, read):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    def results(config):
        part = Component(id="part", service=service, provider=provider, label="Part", config=config)
        spec = ArchSpec(name="Quantities", provider=provider, region="us-central1", components=[part])
        quote = bundled_engine.estimate(spec, require_known=True)
        return [quote.monthly_total, render(spec), render_pulumi_python(spec), render_pulumi_ts(spec)]

    assert results(written) == results(read)
    assert results(written)[0] > 0


def test_a_null_count_takes_the_profile_and_keeps_it_in_the_design(bundled_engine):
    from cloudwright.exporter.terraform import render

    design = _ec2_spec(instance_type="m5.large").model_dump()
    design["components"][0]["config"]["count"] = None
    priced = bundled_engine.price(ArchSpec(**design), workload_profile="medium", require_known=True)
    assert priced.components[0].config["count"] == 3
    assert priced.cost_estimate.monthly_total == pytest.approx(210.24)
    assert "count         = 3" in render(priced)
    resized = bundled_engine.price(priced, workload_profile="large", require_known=True)
    assert resized.components[0].config["count"] == 6


def test_an_rds_disk_and_an_ecs_task_count_reach_each_export(bundled_engine):
    from cloudwright.exporter.cloudformation import render as render_cloudformation
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    parts = [
        Component(id="db", service="rds", provider="aws", label="DB", config={"storage_gb": 500}),
        Component(id="app", service="ecs", provider="aws", label="App", config={"count": 4}),
    ]
    spec = ArchSpec(name="Sizes", provider="aws", region="us-east-1", components=parts)
    hcl = render(spec).replace(" ", "")
    assert "allocated_storage=500\n" in hcl and "desired_count=4\n" in hcl
    python = render_pulumi_python(spec)
    assert "allocated_storage=500," in python and "desired_count=4," in python
    typescript = render_pulumi_ts(spec)
    assert "allocatedStorage: 500," in typescript and "desiredCount: 4," in typescript
    assert "AllocatedStorage: '500'" in render_cloudformation(spec)
    notes = {line.component_id: line.notes for line in bundled_engine.estimate(spec).breakdown}
    assert notes == {"db": "db.t3.medium, 500GB storage", "app": "4x"}


@pytest.mark.parametrize(
    ("config", "tasks"),
    [
        ({}, 1),
        ({"desired_count": 1}, 1),
        ({"count": 0}, 0),
        ({"desired_count": 0, "count": 3}, 0),
        ({"count": 2, "multi_az": True}, 2),
        # The exports do not read these keys.
        ({"node_count": 4, "num_nodes": 4, "instance_count": 4, "min_tasks": 4, "min_instances": 4}, 1),
    ],
)
def test_an_ecs_price_covers_the_tasks_that_the_export_starts(bundled_engine, config, tasks):
    from cloudwright.exporter.terraform import render

    part = Component(id="app", service="ecs", provider="aws", label="App", config=config)
    spec = ArchSpec(name="Tasks", provider="aws", region="us-east-1", components=[part])
    assert f"desired_count={tasks}\n" in render(spec).replace(" ", "")
    assert bundled_engine.estimate(spec, require_known=True).monthly_total == pytest.approx(150 * tasks)


@pytest.mark.parametrize(("config", "tasks"), [({}, 10), ({"desired_count": 2}, 2), ({"node_count": 4}, 10)])
def test_an_ecs_comparison_with_a_profile_keeps_only_the_tasks_of_the_design(bundled_engine, config, tasks):
    part = Component(id="app", service="ecs", provider="aws", label="App", config=config)
    spec = ArchSpec(name="Tasks", provider="aws", region="us-east-1", components=[part])
    assert bundled_engine.estimate(spec, workload_profile="large").monthly_total == pytest.approx(150 * tasks)
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"], "large")
    assert gcp.spec.components[0].config.get("count") == (tasks if "desired_count" in config else None)
    assert "node_count" not in gcp.spec.components[0].config


def test_a_quoted_number_of_read_replicas_exports_the_database(bundled_engine):
    from cloudwright.exporter.terraform import render

    def database(replicas):
        config = {"replicas": replicas}
        part = Component(id="db", service="rds", provider="aws", label="DB", tier=3, config=config)
        return render(ArchSpec(name="Replicas", provider="aws", components=[part]))

    assert database("2") == database(2)


@pytest.mark.parametrize(
    ("service", "config", "name"),
    [("rds", {"storage_gb": "lots"}, "RDS storage in GB"), ("ecs", {"count": 1.5}, "ECS task count")],
)
def test_an_aws_size_that_no_export_can_write_is_refused(bundled_engine, service, config, name):
    from cloudwright.exporter import export_spec

    part = Component(id="part", service=service, provider="aws", label="Part", config=config)
    spec = ArchSpec(name="Refused", provider="aws", region="us-east-1", components=[part])
    reason = f"{name} must be a whole number, zero or more. Check part."
    for fmt in ("terraform", "opentofu", "pulumi-ts", "pulumi-python", "cloudformation"):
        with pytest.raises(ValueError, match=reason):
            export_spec(spec, fmt)
    assert export_spec(spec, "mermaid")
    with pytest.raises(ValueError, match=reason):
        bundled_engine.estimate(spec)
    with pytest.raises(ValueError, match=reason):
        bundled_engine.compare_providers(spec, ["gcp"])


@pytest.mark.parametrize(
    ("provider", "service", "config"),
    [
        ("aws", "rds", {"instance_class": "db.unlisted"}),
        ("aws", "aurora", {}),
        ("azure", "azure_sql", {"tier": "unlisted"}),
        ("aws", "elasticache", {}),
        ("aws", "elasticache", {"node_type": "cache.unlisted"}),
        ("gcp", "memorystore", {}),
        ("gcp", "cloud_sql", {"tier": "db-unlisted"}),
    ],
)
def test_a_typical_price_of_a_database_or_a_cache_has_low_confidence(bundled_engine, provider, service, config):
    part = Component(id="part", service=service, provider=provider, label="Part", config=config)
    spec = ArchSpec(name="Typical", provider=provider, region="us-east-1", components=[part])
    quote = bundled_engine.estimate(spec)
    assert quote.monthly_total > 0
    assert (quote.breakdown[0].confidence, quote.breakdown[0].estimated) == ("low", True)
    assert quote.pricing_confidence == "low"


def test_a_cloud_sql_tier_without_a_price_still_has_its_disk_and_its_real_size_in_the_note(bundled_engine):
    def line(**config):
        part = Component(id="db", service="cloud_sql", provider="gcp", label="DB", config=config)
        spec = ArchSpec(name="Disk", provider="gcp", region="us-central1", components=[part])
        return bundled_engine.estimate(spec).breakdown[0]

    assert line(tier="db-unlisted").monthly == line(tier="db-unlisted", storage_gb=20).monthly
    assert line(tier="db-unlisted").monthly > line(tier="db-unlisted", storage_gb=0).monthly
    assert line(tier="db-f1-micro").notes == "db-f1-micro, 20GB storage"
    assert line(tier="db-f1-micro", storage_gb=5).notes == "db-f1-micro, 10GB storage"
    # The exports and the price read the tier first.
    assert line(tier="db-f1-micro", instance_class="db-custom-4-16384").notes == "db-f1-micro, 20GB storage"


def test_a_gke_comparison_keeps_the_number_of_nodes_that_google_starts(bundled_engine):
    config = {"initial_node_count": 2, "num_nodes": 7, "count": 5}
    part = Component(id="cluster", service="gke", provider="gcp", label="Cluster", config=config)
    spec = ArchSpec(name="Cluster", provider="gcp", region="us-central1", components=[part])
    for alternative in bundled_engine.compare_providers(spec, ["aws", "azure"]):
        assert alternative.spec.components[0].config == {"node_count": 6}
    # Google starts three nodes without a count, and an AKS export starts one.
    spec.components[0].config = {}
    [azure] = bundled_engine.compare_providers(spec, ["azure"])
    assert azure.spec.components[0].config == {"node_count": 3}
    # Without a node count in the design, the profile sets it on the other cloud too.
    spec.components[0].config = {"count": 5}
    [aws] = bundled_engine.compare_providers(spec, ["aws"], "large")
    assert aws.spec.components[0].config["node_count"] == 15


@pytest.mark.parametrize(
    ("config", "nodes", "difference"),
    [
        ({"node_count": 4}, 6, ["6 nodes in place of 4 for cluster"]),
        ({"count": 4}, 6, ["6 nodes in place of 4 for cluster"]),
        ({"desired_count": 5}, 6, ["6 nodes in place of 5 for cluster"]),
        ({"num_nodes": 4}, 6, ["6 nodes in place of 4 for cluster"]),
        ({"node_count": 3}, 3, []),
        ({}, 3, []),
        # Another cloud reads these as no count.
        ({"count": 1.5}, 3, []),
        ({"count": 0}, 3, []),
    ],
)
def test_a_comparison_with_gke_shows_the_nodes_that_google_adds(bundled_engine, config, nodes, difference):
    part = Component(id="cluster", service="eks", provider="aws", label="Cluster", config=config)
    spec = ArchSpec(name="Cluster", provider="aws", region="us-east-1", components=[part])
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"])
    assert gcp.spec.cost_estimate.breakdown[0].notes == f"{nodes} nodes"
    assert gcp.key_differences == [*difference, "gke instead of eks"]


@pytest.mark.parametrize(("config", "difference"), [({}, ["51 nodes in place of 50 for cluster"]), ({"count": 3}, [])])
def test_a_comparison_shows_the_nodes_that_google_adds_to_a_profile(bundled_engine, config, difference):
    part = Component(id="cluster", service="eks", provider="aws", label="Cluster", config=config)
    spec = ArchSpec(name="Cluster", provider="aws", region="us-east-1", components=[part])
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"], "enterprise")
    assert gcp.key_differences == [*difference, "gke instead of eks"]


def test_a_comparison_shows_the_added_nodes_of_each_cluster(bundled_engine):
    parts = [
        Component(id=f"cluster{n}", service="eks", provider="aws", label="Cluster", config={"node_count": 4})
        for n in range(7)
    ]
    spec = ArchSpec(name="Clusters", provider="aws", region="us-east-1", components=parts)
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"])
    assert sum("6 nodes in place of 4" in line for line in gcp.key_differences) == 7


def test_a_comparison_leaves_out_the_check_results_of_the_source_design(bundled_engine):
    from cloudwright.design_constraints import DesignOptions, assess_design

    spec = assess_design(_ec2_spec(instance_type="m5.large"), DesignOptions(provider="aws"))
    spec.metadata["critique"] = {"score": 90}
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"])
    assert not {"requirements", "design_pricing", "critique"} & gcp.spec.metadata.keys()
    assert "requirements" in spec.metadata


def test_a_comparison_does_not_export_the_terraform_module_of_the_source_cloud(bundled_engine):
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec(instance_type="m5.large")
    module = {"terraform": {"source": "./compute-module"}, "component_ids": ["web"], "expected_component_count": 1}
    spec.metadata = {"modules": {"instances": {"compute": {**module, "approved": True}}}}
    assert "./compute-module" in render(spec)
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"])
    exported = render(gcp.spec)
    assert "google_compute_instance" in exported and "./compute-module" not in exported


def test_a_database_comparison_keeps_the_disk_that_the_design_exports(bundled_engine):
    config = {"allocated_storage": 300, "storage_gb": 50}
    part = Component(id="db", service="rds", provider="aws", label="DB", config=config)
    spec = ArchSpec(name="Disk", provider="aws", region="us-east-1", components=[part])
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"])
    assert gcp.spec.components[0].config == {"storage_gb": 300}
    spec.components[0].config = {}
    [gcp] = bundled_engine.compare_providers(spec, ["gcp"], "large")
    own = bundled_engine.price(spec, workload_profile="large").components[0].config["storage_gb"]
    assert gcp.spec.components[0].config["storage_gb"] == own > 20


def test_a_quote_without_a_finite_total_is_refused(bundled_engine):
    part = Component(id="files", service="waf", provider="aws", label="Files", config={"rules": 3e307})
    more = part.model_copy(update={"id": "more"})
    requests = {"monthly_requests": 10**160, "avg_duration_ms": 10**160}
    function = part.model_copy(update={"service": "lambda", "config": requests})
    vm = part.model_copy(update={"service": "ec2", "config": {"count": 1e308}})
    for parts, where in (([part, more], "$"), ([function], " Check files."), ([vm], " Check files.")):
        spec = ArchSpec(name="Too large", provider="aws", region="us-east-1", components=parts)
        with pytest.raises(ValueError, match=f"exceed the supported estimate range\\.{where}"):
            bundled_engine.estimate(spec, require_known=True)


def test_a_focus_row_has_the_region_of_its_component(bundled_engine):
    import csv
    from io import StringIO

    from cloudwright.focus import to_focus_csv

    parts = [
        Component(id="near", service="cloud_run", provider="gcp", label="Near"),
        Component(id="far", service="cloud_run", provider="gcp", label="Far", config={"region": "europe-west1"}),
        # A spreadsheet runs a cell with "=" as a formula.
        Component(id="files", service="cloud_storage", provider="gcp", label="Files", config={"location": "=1+1"}),
        Component(id="other", service="+cmd", provider="gcp", label="Other"),
    ]
    spec = ArchSpec(
        name="Regions", provider="gcp", region="us-central1", metadata={"gcp_use_design_region": True}, components=parts
    )
    estimate = bundled_engine.estimate(spec)
    rows = list(csv.DictReader(StringIO(to_focus_csv(estimate))))
    transfer = to_focus_csv(estimate.model_copy(update={"region": "=2+2", "data_transfer_monthly": 5}))
    assert ",data-transfer,'=2+2," in transfer.splitlines()[-1]
    regions = {row["ResourceId"]: row["RegionId"] for row in rows}
    assert regions == {"near": "us-central1", "far": "europe-west1", "files": "'=1+1", "other": "us-central1"}
    assert rows[3]["ServiceName"] == "'+cmd"


def test_a_refused_quantity_names_its_key_and_component(bundled_engine):
    spec = _ec2_spec()
    spec.components[0].config["storage_gb"] = -5
    with pytest.raises(ValueError, match="Check storage_gb of web"):
        bundled_engine.estimate(spec, require_known=True)


@pytest.mark.parametrize("config", [{"storage_gb": -5}, {"storage_gb": 10.5}, {"availability_type": "HA"}])
@pytest.mark.parametrize("require_known", [False, True])
def test_cloud_sql_refuses_a_value_also_for_a_tier_without_a_price(bundled_engine, config, require_known):
    from cloudwright.exporter.terraform import render

    part = Component(id="db", service="cloud_sql", provider="gcp", label="DB", config={"tier": "db-none", **config})
    spec = ArchSpec(name="Unlisted tier", provider="gcp", region="us-central1", components=[part])
    with pytest.raises(ValueError):
        render(spec)
    with pytest.raises(ValueError):
        bundled_engine.estimate(spec, require_known=require_known)


@pytest.mark.parametrize(
    ("region", "confidence"), [("us-east-1", "high"), ("us-east-2", "medium"), ("eu-central-1", "medium")]
)
def test_an_aws_region_without_catalog_prices_is_not_exact(bundled_engine, region, confidence):
    assert bundled_engine.estimate(_rds_spec(region)).breakdown[0].confidence == confidence


@pytest.mark.parametrize(
    ("provider", "region", "target", "expected"),
    [
        ("gcp", "europe-west4", "aws", "eu-west-1"),
        ("gcp", "us-west4", "aws", "us-west-2"),
        ("gcp", "australia-southeast1", "azure", "southeastasia"),
        ("azure", "northeurope", "aws", "eu-west-1"),
        ("azure", "westus3", "gcp", "us-west1"),
        ("azure", "japaneast", "gcp", "asia-southeast1"),
        ("aws", "eu-central-1", "azure", "westeurope"),
        ("aws", "ap-south-1", "gcp", "asia-southeast1"),
        ("aws", "sa-east-1", "gcp", "us-central1"),
    ],
)
def test_a_comparison_stays_in_the_area_of_the_design_and_names_the_move(
    bundled_engine, provider, region, target, expected
):
    storage = {"aws": "s3", "gcp": "cloud_storage", "azure": "blob_storage"}[provider]
    part = Component(id="files", service=storage, provider=provider, label="Files")
    spec = ArchSpec(name="Area", provider=provider, region=region, components=[part])
    [alternative] = bundled_engine.compare_providers(spec, [target])
    assert alternative.spec.region == expected
    assert alternative.key_differences[0] == f"Region {expected} in place of {region}"


def test_a_comparison_between_catalog_regions_does_not_report_a_move(bundled_engine):
    [alternative] = bundled_engine.compare_providers(_ec2_spec("eu-west-1"), ["azure"])
    assert alternative.spec.region == "westeurope"
    assert not any("Region" in difference for difference in alternative.key_differences)


@pytest.mark.parametrize(
    ("config", "sku", "monthly"),
    [
        ({}, "t3.medium", 30.37),
        ({"machine_type": "m5.large"}, "m5.large", 70.08),
        ({"vm_size": "m5.large"}, "m5.large", 70.08),
        ({"instance_type": "m5.large", "machine_type": "t3.medium"}, "m5.large", 70.08),
    ],
)
def test_existing_ec2_vm_uses_the_exported_sku_in_strict_comparison(bundled_engine, config, sku, monthly):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec()
    spec.provider = "gcp"
    spec.region = "us-central1"
    spec.components[0].config = config
    [alternative] = bundled_engine.compare_providers(spec, ["aws"], require_known=True)
    assert alternative.total_complete
    assert alternative.monthly_total == pytest.approx(monthly)
    assert sku in alternative.spec.cost_estimate.breakdown[0].notes
    assert f'instance_type="{sku}"' in render(alternative.spec).replace(" ", "")
    assert f'instance_type="{sku}"' in render_pulumi_python(alternative.spec)
    assert f'instanceType: "{sku}"' in render_pulumi_ts(alternative.spec)


@pytest.mark.parametrize(("provider", "hourly"), [("aws", 0.096), ("gcp", 0.0971), ("azure", 0.096)])
@pytest.mark.parametrize("count", [None, 0, 1, 4])
def test_vm_quote_and_exports_agree_on_replicas(bundled_engine, provider, hourly, count):
    import ast

    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec(instance_type="m5.large")
    if count is not None:
        spec.components[0].config["count"] = count
    if provider == "aws":
        estimate = bundled_engine.estimate(spec, require_known=True)
    else:
        [alternative] = bundled_engine.compare_providers(spec, [provider], require_known=True)
        assert alternative.total_complete
        spec = alternative.spec
        estimate = spec.cost_estimate

    assert estimate.monthly_total == pytest.approx(round(hourly * 730 * (1 if count is None else count), 2))
    hcl = render(spec).replace(" ", "")
    python = render_pulumi_python(spec)
    typescript = render_pulumi_ts(spec)
    ast.parse(python)
    if count in (None, 1):
        assert "count=" not in hcl
        assert "while web_replica" not in python
        assert "for (let web_replica" not in typescript
    else:
        assert hcl.count(f"count={count}\n") == (2 if provider == "azure" else 1)
        if count == 0 and provider == "aws":
            assert "aws.ec2.Instance(" not in python and "new aws.ec2.Instance(" not in typescript
            assert "get_parameter_output(" not in python and "getParameterOutput(" not in typescript
        else:
            assert f"while web_replica < {count}:" in python
            assert f"web_replica < {count};" in typescript
    if provider == "azure":
        nic_ref = "azurerm_network_interface.web_nic"
        assert f"{nic_ref}{'[count.index]' if count not in (None, 1) else ''}.id" in hcl
        assert "id=web_nic.id" in python
        assert "id: webNic.id" in typescript


@pytest.mark.parametrize("count", ["many", 1.5, -1, True])
def test_invalid_vm_counts_are_rejected_in_both_price_policies_and_exports(bundled_engine, count):
    from cloudwright.cost import check_pricing_quantities
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    spec = _ec2_spec()
    spec.components[0].config["count"] = count
    with pytest.raises(ValueError, match="Check (count of )?web"):
        check_pricing_quantities(spec)
    for require_known in (False, True):
        with pytest.raises(ValueError):
            bundled_engine.estimate(spec, require_known=require_known)
    for exporter in (render, render_pulumi_python, render_pulumi_ts):
        with pytest.raises(ValueError, match="VM count"):
            exporter(spec)


@pytest.mark.parametrize(
    ("source", "source_service", "source_config", "target", "selector", "sku", "monthly"),
    [
        ("aws", "ec2", {"instance_type": "m5.large"}, "azure", "size", "Standard_D2s_v5", 70.08),
        ("aws", "ec2", {"instance_type": "m5.large"}, "gcp", "machine_type", "n2-standard-2", 70.88),
        ("gcp", "compute_engine", {"machine_type": "e2-standard-2"}, "aws", "instance_type", "t3.large", 60.74),
        ("gcp", "compute_engine", {"machine_type": "e2-standard-2"}, "azure", "size", "Standard_D2s_v5", 70.08),
        ("azure", "virtual_machines", {"size": "Standard_D2s_v5"}, "gcp", "machine_type", "e2-standard-2", 48.92),
        (
            "azure",
            "virtual_machines",
            {"size": "Standard_D2s_v5", "vm_size": "Standard_B2s"},
            "aws",
            "instance_type",
            "m5.large",
            70.08,
        ),
    ],
)
def test_vm_comparison_prices_the_sku_exported_by_the_target(
    bundled_engine, source, source_service, source_config, target, selector, sku, monthly
):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    regions = {"aws": "us-east-1", "azure": "eastus", "gcp": "us-central1"}
    spec = ArchSpec(
        name="VM comparison",
        provider=source,
        region=regions[source],
        components=[
            Component(id="web", service=source_service, provider=source, label="Web", config=source_config),
        ],
    )
    [alternative] = bundled_engine.compare_providers(spec, [target], require_known=True)

    assert alternative.total_complete
    assert alternative.monthly_total == pytest.approx(monthly)
    assert f'{selector}="{sku}"' in render(alternative.spec).replace(" ", "")
    if target == "azure":
        assert f'vm_size="{sku}"' in render_pulumi_python(alternative.spec)
        assert f'vmSize: "{sku}"' in render_pulumi_ts(alternative.spec)
    assert spec.components[0].config == source_config


@pytest.mark.parametrize(
    "config",
    [{"size": "Standard_D2s_v5", "instance_type": "Standard_B2s"}, {"vm_size": "Standard_D2s_v5"}],
)
def test_azure_vm_pricing_and_export_share_the_legacy_size_selectors(bundled_engine, config):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    spec = ArchSpec(
        name="Azure VM",
        provider="azure",
        region="eastus",
        components=[Component(id="web", service="virtual_machines", provider="azure", label="Web", config=config)],
    )

    assert bundled_engine.estimate(spec, require_known=True).monthly_total == pytest.approx(70.08)
    assert 'size="Standard_D2s_v5"' in render(spec).replace(" ", "")
    assert 'vm_size="Standard_D2s_v5"' in render_pulumi_python(spec)
    assert 'vmSize: "Standard_D2s_v5"' in render_pulumi_ts(spec)

    spec.components[0].config["size"] = "Unknown_Azure_VM_SKU"
    assert bundled_engine.estimate(spec, require_known=True).unpriced_components == ["web"]


@pytest.mark.parametrize(("require_known", "monthly"), [(False, 48.92), (True, None)])
def test_vm_comparison_keeps_unmapped_sizing_out_of_the_target_quote_and_export(bundled_engine, require_known, monthly):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render
    from cloudwright.spec import Connection

    spec = ArchSpec(
        name="Azure migration",
        provider="azure",
        region="eastus",
        components=[
            Component(
                id="web",
                service="virtual_machines",
                provider="azure",
                label="Web",
                config={"size": "Standard_D4as_v5", "region": "eastus"},
            ),
            Component(
                id="worker",
                service="virtual_machines",
                provider="azure",
                label="Worker",
                config={"size": "Standard_D2s_v5"},
            ),
        ],
        connections=[Connection(source="web", target="worker", estimated_monthly_gb=100)],
    )
    [alternative] = bundled_engine.compare_providers(spec, ["gcp"], require_known=require_known)
    projected = alternative.spec

    assert not alternative.total_complete
    if monthly is None:
        assert alternative.monthly_total is None
    else:
        assert alternative.monthly_total == pytest.approx(monthly)
    assert alternative.priced_subtotal == pytest.approx(48.92)
    assert projected.cost_estimate.unpriced_components == ["web"]
    assert projected.cost_estimate.omitted_transfer_connections == [0]
    assert "No gcp VM SKU equivalent for web (Standard_D4as_v5)" in alternative.key_differences
    assert projected.components[0].config == {"size": "Standard_D4as_v5", "region": "eastus"}

    restored = ArchSpec.model_validate_json(projected.model_dump_json())
    repriced = bundled_engine.estimate(restored, require_known=require_known)
    assert repriced.monthly_total == pytest.approx(48.92)
    assert repriced.unpriced_components == ["web"]
    assert repriced.omitted_transfer_connections == [0]
    assert "VM services are unsupported for their assigned provider" in repriced.pricing_confidence_detail

    hcl = render(projected)
    assert 'resource "google_compute_instance" "worker"' in hcl
    assert 'resource "google_compute_instance" "web"' not in hcl
    for program in (hcl, render_pulumi_python(projected), render_pulumi_ts(projected)):
        assert "e2-standard-2" in program
        assert "e2-medium" not in program
        assert "Unsupported" in program


@pytest.mark.parametrize(
    ("service", "assigned_provider", "config"),
    [("lambda", "gcp", {}), ("alb", "gcp", {}), ("cloudfront", "azure", {"estimated_gb": 500}), ("iam", "gcp", {})],
)
def test_strict_pricing_rejects_foreign_managed_services(bundled_engine, service, assigned_provider, config):
    from cloudwright.change_review import review_change
    from cloudwright.spec import Connection

    base = _ec2_spec(instance_type="m5.large")
    base.components.append(Component(id="edge", provider="aws", service=service, label="Edge", config=config))
    base.connections = [Connection(source="edge", target="web", estimated_monthly_gb=10)]
    head = base.model_copy(deep=True)
    head.components[1].provider = assigned_provider

    source = bundled_engine.estimate(base, require_known=True)
    estimate = bundled_engine.estimate(head, require_known=True)
    assert source.unpriced_components == []
    assert estimate.unpriced_components == ["edge"]
    assert estimate.omitted_transfer_connections == [0]
    assert [cost.component_id for cost in estimate.breakdown] == ["web"]
    assert bundled_engine.catalog.get_service_pricing_with_match(
        service, assigned_provider, config, require_known_sku=True
    ) == (None, False)

    review = review_change(base, head, engine=bundled_engine)
    assert review.cost.head.monthly_total is None
    assert review.cost.delta_monthly is None


def test_strict_review_cannot_price_s3_under_an_unsupported_provider(bundled_engine):
    from cloudwright.change_review import review_change
    from cloudwright.exporter.terraform import render

    base = ArchSpec(
        name="Object storage",
        provider="aws",
        region="us-east-1",
        components=[Component(id="bucket", provider="aws", service="s3", label="S3")],
    )
    head = base.model_copy(deep=True)
    head.components[0].provider = "databricks"
    result = review_change(base, head, engine=bundled_engine)
    assert result.cost.base.monthly_total == pytest.approx(1.15)
    assert result.cost.head.monthly_total is None
    assert result.cost.head.unpriced_components == ["bucket"]
    assert result.cost.delta_monthly is None
    assert 'resource "aws_s3_bucket"' not in render(head)


@pytest.mark.parametrize("require_known", [False, True])
def test_cloud_sql_comparison_leaves_an_unmapped_rds_class_unpriced(bundled_engine, require_known):
    from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
    from cloudwright.exporter.terraform import render

    source = ArchSpec.from_file(Path(__file__).resolve().parents[3] / "examples/change-review/base.yaml")
    [alternative] = bundled_engine.compare_providers(source, ["gcp"], require_known=require_known)
    database = next(component for component in alternative.spec.components if component.id == "db")
    assert database.config["instance_class"] == "db.r5.large"
    assert not alternative.total_complete
    assert any("Cloud SQL tier equivalent for db (db.r5.large)" in item for item in alternative.key_differences)
    restored = ArchSpec.model_validate_json(alternative.spec.model_dump_json())
    assert "db" in bundled_engine.estimate(restored, require_known=require_known).unpriced_components
    for export in (render(restored), render_pulumi_python(restored), render_pulumi_ts(restored)):
        assert "db.r5.large" not in export
        assert "Unsupported" in export


def test_saved_profile_defaults_can_be_replaced_without_a_false_review_delta(bundled_engine):
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.exporter.terraform import render
    from cloudwright.spec import Connection

    source = _ec2_spec()
    source.components.append(source.components[0].model_copy(update={"id": "api"}))
    source.connections = [Connection(source="web", target="api")]
    original = source.model_dump()
    medium = bundled_engine.price(source, workload_profile="medium", require_known=True)
    reloaded = ArchSpec.model_validate_json(medium.model_dump_json())
    current = bundled_engine.estimate(reloaded, require_known=True)
    assert current.monthly_total == medium.cost_estimate.monthly_total
    assert current.defaulted_transfer_connections == [0]
    assert "count=3" in render(reloaded).replace(" ", "")

    options = {"pricing_tier": "reserved_1yr", "workload_profile": "large"}
    refreshed = bundled_engine.price(reloaded, **options, require_known=True)
    assert bundled_engine.estimate(source, **options, require_known=True).monthly_total == pytest.approx(308.66)
    assert refreshed.cost_estimate.monthly_total == pytest.approx(308.66)
    assert [component.config["count"] for component in refreshed.components] == [6, 6]
    assert [connection.estimated_monthly_gb for connection in refreshed.connections] == [1000]
    assert refreshed.cost_estimate.defaulted_transfer_connections == [0]
    assert "count=6" in render(refreshed).replace(" ", "")
    report = review_change(source, reloaded, ChangeReviewOptions(**options), engine=bundled_engine)
    assert report.cost.delta_monthly == 0
    assert source.model_dump() == original
    assert reloaded.model_dump() == medium.model_dump()
