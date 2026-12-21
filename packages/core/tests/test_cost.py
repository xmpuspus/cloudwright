"""Tests for the cost engine."""

import pytest
from cloudwright.spec import ArchSpec, Component, Connection


def _sample_spec() -> ArchSpec:
    return ArchSpec(
        name="Cost Test",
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
                id="db",
                service="rds",
                provider="aws",
                label="DB",
                tier=3,
                config={"instance_class": "db.t3.medium", "engine": "postgres", "storage_gb": 100},
            ),
            Component(
                id="storage",
                service="s3",
                provider="aws",
                label="Storage",
                tier=4,
                config={"storage_gb": 100},
            ),
        ],
        connections=[
            Connection(source="web", target="db"),
            Connection(source="web", target="storage"),
        ],
    )


class TestCostEngine:
    def test_estimate_returns_cost(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        assert estimate.monthly_total > 0
        assert len(estimate.breakdown) == 3
        assert estimate.currency == "USD"

    def test_each_component_has_cost(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        for item in estimate.breakdown:
            assert item.monthly >= 0
            assert item.component_id
            assert item.service

    def test_total_equals_sum(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        component_sum = sum(item.monthly for item in estimate.breakdown)
        # Total includes data transfer too
        assert estimate.monthly_total == pytest.approx(component_sum + estimate.data_transfer_monthly, abs=0.01)

    def test_empty_spec(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        spec = ArchSpec(name="Empty", provider="aws", region="us-east-1", components=[], connections=[])
        estimate = engine.estimate(spec)
        assert estimate.monthly_total == 0.0

    @pytest.mark.parametrize("selector", [None, "", "  ", 42, ["m5.large"]])
    @pytest.mark.parametrize(
        ("provider", "service", "key"),
        [
            ("aws", "ec2", "instance_type"),
            ("gcp", "compute_engine", "machine_type"),
            ("azure", "virtual_machines", "size"),
        ],
    )
    def test_strict_vm_pricing_leaves_an_explicit_invalid_selector_unpriced(self, provider, service, key, selector):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="Invalid VM size",
            provider=provider,
            components=[Component(id="web", provider=provider, service=service, label="Web", config={key: selector})],
        )
        estimate = CostEngine().estimate(spec, require_known=True)
        assert estimate.unpriced_components == ["web"]
        assert not estimate.breakdown

    def test_case_insensitive_provider_preserves_vm_prices_and_transfer_classification(self):
        from cloudwright.cost import CostEngine
        from cloudwright.exporter.terraform import render

        engine = CostEngine()
        spec = _sample_spec()
        spec.components[0].config["count"] = 2
        spec.connections[0].estimated_monthly_gb = 100
        lower = engine.estimate(spec, require_known=True)
        spec.provider = "AWS"
        spec.components[0].provider = "aWs"
        upper = engine.estimate(spec, require_known=True)
        assert upper.breakdown == lower.breakdown
        assert upper.data_transfer_monthly == pytest.approx(lower.data_transfer_monthly)
        assert upper.unpriced_components == []
        assert 'resource "aws_instance" "web"' in render(spec)
        spec.region = "eu-west-1"
        [alternative] = engine.compare_providers(spec, ["AWS", "GCP", "gcp"], require_known=True)
        assert alternative.provider == "gcp"
        assert alternative.spec.region == "europe-west1"

    def test_price_materializes_profile_defaults_in_the_saved_architecture(self):
        from cloudwright.cost import CostEngine
        from cloudwright.exporter.pulumi import render_pulumi_python, render_pulumi_ts
        from cloudwright.exporter.terraform import render

        source = _sample_spec()
        source.components[2].config["storage_gb"] = 0
        source.connections[1].estimated_monthly_gb = 0
        snapshot = source.model_dump()
        engine = CostEngine()
        priced = engine.price(source, workload_profile="large", require_known=True)
        assert source.model_dump() == snapshot
        assert priced.components[0].config["count"] == 6
        assert priced.components[2].config["storage_gb"] == 0
        assert priced.connections[0].estimated_monthly_gb == 1000
        assert priced.connections[1].estimated_monthly_gb == 0
        assert priced.cost_estimate.defaulted_transfer_connections == [0]
        assert priced.cost_estimate.workload_profile == "large"
        assert "count=6" in render(priced).replace(" ", "")
        assert "while web_replica < 6:" in render_pulumi_python(priced)
        assert "web_replica < 6;" in render_pulumi_ts(priced)
        reloaded = ArchSpec.model_validate_json(priced.model_dump_json())
        assert engine.estimate(reloaded, require_known=True).monthly_total == priced.cost_estimate.monthly_total


class TestPricingTiers:
    def test_on_demand_is_default(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        assert estimate.monthly_total > 0

    def test_reserved_1yr_cheaper_than_on_demand(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        on_demand = engine.estimate(_sample_spec(), pricing_tier="on_demand")
        reserved = engine.estimate(_sample_spec(), pricing_tier="reserved_1yr")
        assert reserved.monthly_total < on_demand.monthly_total

    def test_reserved_3yr_cheaper_than_1yr(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        one_yr = engine.estimate(_sample_spec(), pricing_tier="reserved_1yr")
        three_yr = engine.estimate(_sample_spec(), pricing_tier="reserved_3yr")
        assert three_yr.monthly_total < one_yr.monthly_total

    def test_spot_cheapest(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        on_demand = engine.estimate(_sample_spec(), pricing_tier="on_demand")
        spot = engine.estimate(_sample_spec(), pricing_tier="spot")
        assert spot.monthly_total < on_demand.monthly_total

    def test_unknown_tier_falls_back_to_on_demand(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        on_demand = engine.estimate(_sample_spec(), pricing_tier="on_demand")
        unknown = engine.estimate(_sample_spec(), pricing_tier="nonexistent_tier")
        assert unknown.monthly_total == on_demand.monthly_total


class TestDataTransferCost:
    def test_no_transfer_when_no_gb_specified(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        assert estimate.data_transfer_monthly == 0.0

    def test_transfer_cost_with_estimated_gb(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="Transfer Test",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="cdn", service="cloudfront", provider="aws", label="CDN", tier=0, config={}),
                Component(id="web", service="ec2", provider="aws", label="Web", tier=2, config={}),
            ],
            connections=[
                Connection(source="cdn", target="web", estimated_monthly_gb=500.0),
            ],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        assert estimate.data_transfer_monthly > 0

    def test_cross_provider_transfer_costs_more(self):
        from cloudwright.cost import CostEngine

        same_provider = ArchSpec(
            name="Same",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="a", service="s3", provider="aws", label="A", tier=4, config={}),
                Component(id="b", service="ec2", provider="aws", label="B", tier=2, config={}),
            ],
            connections=[Connection(source="a", target="b", estimated_monthly_gb=100.0)],
        )
        cross_provider = ArchSpec(
            name="Cross",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="a", service="s3", provider="aws", label="A", tier=4, config={}),
                Component(id="b", service="compute_engine", provider="gcp", label="B", tier=2, config={}),
            ],
            connections=[Connection(source="a", target="b", estimated_monthly_gb=100.0)],
        )
        engine = CostEngine()
        same_est = engine.estimate(same_provider)
        cross_est = engine.estimate(cross_provider)
        assert cross_est.data_transfer_monthly > same_est.data_transfer_monthly

    def test_data_transfer_included_in_total(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="Transfer Total",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="s", service="s3", provider="aws", label="S3", tier=4, config={}),
                Component(id="w", service="ec2", provider="aws", label="Web", tier=2, config={}),
            ],
            connections=[Connection(source="s", target="w", estimated_monthly_gb=1000.0)],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        component_sum = sum(c.monthly for c in estimate.breakdown)
        assert estimate.monthly_total == pytest.approx(component_sum + estimate.data_transfer_monthly, abs=0.01)
        assert estimate.data_transfer_monthly > 0

    def test_estimate_has_data_transfer_field(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        estimate = engine.estimate(_sample_spec())
        assert hasattr(estimate, "data_transfer_monthly")


class TestCostAccuracy:
    """Validate that cost estimates are production-realistic (not $5 stubs)."""

    def test_three_tier_web_app(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="3-Tier Web App",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="alb", service="alb", provider="aws", label="ALB", tier=1, config={}),
                Component(
                    id="web",
                    service="ec2",
                    provider="aws",
                    label="Web",
                    tier=2,
                    config={"instance_type": "m5.large", "count": 2},
                ),
                Component(
                    id="db",
                    service="rds",
                    provider="aws",
                    label="DB",
                    tier=3,
                    config={"instance_class": "db.r5.large", "engine": "postgres", "storage_gb": 100},
                ),
                Component(id="cache", service="elasticache", provider="aws", label="Redis", tier=3, config={}),
            ],
            connections=[],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        # A real 3-tier app should cost hundreds per month, not $5
        assert estimate.monthly_total > 300, f"Total ${estimate.monthly_total} is unrealistically low"

    def test_kubernetes_cluster(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="K8s App",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="cluster", service="eks", provider="aws", label="EKS", tier=2, config={}),
            ],
            connections=[],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        # EKS with default 3x multiplier: base ~$400 * 3 = $1200
        assert estimate.monthly_total >= 200, f"EKS at ${estimate.monthly_total} is too cheap"

    def test_serverless_api(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="Serverless API",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="api", service="api_gateway", provider="aws", label="API GW", tier=1, config={}),
                Component(id="fn", service="lambda", provider="aws", label="Lambda", tier=2, config={}),
                Component(id="table", service="dynamodb", provider="aws", label="DDB", tier=3, config={}),
            ],
            connections=[],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        # Serverless should still cost something realistic
        assert estimate.monthly_total > 10, f"Serverless at ${estimate.monthly_total} is suspiciously cheap"

    def test_data_pipeline(self):
        from cloudwright.cost import CostEngine

        spec = ArchSpec(
            name="Data Pipeline",
            provider="aws",
            region="us-east-1",
            components=[
                Component(
                    id="store", service="s3", provider="aws", label="Data Lake", tier=4, config={"storage_gb": 500}
                ),
                Component(id="dw", service="redshift", provider="aws", label="Warehouse", tier=3, config={}),
                Component(id="ml", service="sagemaker", provider="aws", label="ML", tier=4, config={}),
            ],
            connections=[],
        )
        engine = CostEngine()
        estimate = engine.estimate(spec)
        assert estimate.monthly_total > 200, f"Data pipeline at ${estimate.monthly_total} is too low"

    def test_multi_az_doubles_db_cost(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        single_az = ArchSpec(
            name="Single AZ",
            provider="aws",
            region="us-east-1",
            components=[
                Component(
                    id="db",
                    service="rds",
                    provider="aws",
                    label="DB",
                    tier=3,
                    config={"instance_class": "db.t3.medium", "multi_az": False},
                ),
            ],
            connections=[],
        )
        multi_az = ArchSpec(
            name="Multi AZ",
            provider="aws",
            region="us-east-1",
            components=[
                Component(
                    id="db",
                    service="rds",
                    provider="aws",
                    label="DB",
                    tier=3,
                    config={"instance_class": "db.t3.medium", "multi_az": True},
                ),
            ],
            connections=[],
        )
        single_est = engine.estimate(single_az)
        multi_est = engine.estimate(multi_az)
        ratio = multi_est.monthly_total / single_est.monthly_total
        assert 1.9 <= ratio <= 2.1, f"Multi-AZ ratio {ratio:.2f} should be ~2x"

    def test_eks_default_3x_multiplier(self):
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        # EKS without explicit node count gets 3x multiplier (simulates 3-node cluster)
        eks_default = ArchSpec(
            name="EKS Default",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="cluster", service="eks", provider="aws", label="EKS", tier=2, config={}),
            ],
            connections=[],
        )
        # EKS with explicit 2 nodes should be cheaper (2x base, no 3x multiplier)
        eks_two_nodes = ArchSpec(
            name="EKS Two Nodes",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="cluster", service="eks", provider="aws", label="EKS", tier=2, config={"node_count": 2}),
            ],
            connections=[],
        )
        default_est = engine.estimate(eks_default)
        two_node_est = engine.estimate(eks_two_nodes)
        # Default (3x multiplier) should cost more than explicit 2-node
        assert default_est.monthly_total > two_node_est.monthly_total
